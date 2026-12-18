"""Document downloader with retry logic and shared browser pool."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urljoin, urlparse

from core.config import load_env, logger
from core.net_guard import UnsafeURLError, validate_public_url

from crawler.auth_session import AuthenticationRequiredError, HttpSession, get_session

MAX_RETRIES = 3
MAX_REDIRECTS = 5
USER_AGENT = "regulatory-pipeline/1.0"
_MAX_RETRY_AFTER = 60.0

_PDF_MIME_TYPES = {
    "application/pdf",
    "application/x-pdf",
    "application/acrobat",
    "applications/vnd.pdf",
    "application/octet-stream",
    "binary/octet-stream",
}
_HTML_PATH_EXTENSIONS = {
    ".html",
    ".htm",
    ".shtml",
    ".xhtml",
    ".php",
    ".asp",
    ".aspx",
    ".jsp",
    ".do",
    ".action",
    ".cgi",
    ".xml",
    ".json",
    ".txt",
}


class DownloadTooLargeError(ValueError):
    """Conteúdo excede o limite configurado — não adianta repetir."""


class TooManyRedirectsError(ValueError):
    """Redirecionamentos em excesso (ou sem Location)."""


class InvalidPDFError(ValueError):
    """Resposta não é um PDF íntegro (assinatura/MIME/truncamento)."""


class NotPDFContentError(InvalidPDFError):
    """Conteúdo não começa com ``%PDF-``; pode ser uma página HTML."""


class DownloadHTTPError(RuntimeError):
    """Erro HTTP tipado durante o download."""

    def __init__(
        self,
        status_code: int,
        url: str,
        *,
        retry_after: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.url = url
        self.retry_after = retry_after
        super().__init__(f"HTTP {status_code} ao baixar {url}")


class PermanentHTTPError(DownloadHTTPError):
    """4xx que não deve ser repetido (ex.: 400, 405)."""


class ResourceNotFoundError(PermanentHTTPError):
    """404/410: recurso inexistente — não adianta repetir."""


class RateLimitError(DownloadHTTPError):
    """429: respeita ``Retry-After`` quando presente."""


class ServerError(DownloadHTTPError):
    """5xx/408: falha transitória do servidor, pode repetir."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(load_env().get(name, default))
    except (TypeError, ValueError):
        return default


def max_download_bytes() -> int:
    """Limite de bytes por download (env ``MAX_DOWNLOAD_MB``, padrão 50 MB)."""
    return max(1, _env_int("MAX_DOWNLOAD_MB", 50)) * 1024 * 1024


def max_html_bytes() -> int:
    """Limite de bytes para conteúdo HTML renderizado (padrão 5 MB)."""
    return max(1, _env_int("MAX_HTML_MB", 5)) * 1024 * 1024


def download_timeout() -> float:
    """Timeout (segundos) de downloads HTTP (env ``DOWNLOAD_TIMEOUT``)."""
    try:
        value = float(load_env().get("DOWNLOAD_TIMEOUT", "120"))
    except (TypeError, ValueError):
        value = 120.0
    return max(1.0, value)


def is_pdf_bytes(data: bytes) -> bool:
    """Detecta PDF pela assinatura ``%PDF-`` (não pela extensão da URL)."""
    return bool(data) and data.startswith(b"%PDF-")


def _mime_type(content_type: str | None) -> str | None:
    if not content_type:
        return None
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime or None


def validate_pdf(data: bytes, content_type: str | None = None) -> None:
    """Valida assinatura, MIME e integridade básica de um PDF.

    ``content_type`` ausente é aceito (alguns servidores não enviam o header);
    quando presente, precisa ser compatível com PDF. O marcador ``%%EOF``
    evita gravar como PDF uma resposta truncada (ex.: login HTML ou corte de
    rede).
    """
    if not data:
        raise InvalidPDFError("PDF vazio")
    if not is_pdf_bytes(data):
        raise NotPDFContentError("conteúdo não começa com a assinatura %PDF-")
    mime = _mime_type(content_type)
    if mime is not None and mime not in _PDF_MIME_TYPES:
        raise InvalidPDFError(f"Content-Type incompatível com PDF: {mime}")
    if len(data) < 12 or b"%%EOF" not in data[-1024:]:
        raise InvalidPDFError("PDF truncado ou sem marcador %%EOF")


def _display_url(url: str) -> str:
    """URL sem query/fragment para logs e mensagens (evita vazar tokens)."""
    parsed = urlparse(url)
    return parsed._replace(query="", fragment="").geturl()


def _is_pdf_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf")


def _looks_like_file_endpoint(url: str) -> bool:
    path = urlparse(url).path.lower()
    if not path or path.endswith("/"):
        return False
    return Path(path).suffix.lower() not in _HTML_PATH_EXTENSIONS


def _auth_required_message(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    msg = (
        f"Autenticação necessária (HTTP 401/403) para {_display_url(url)}. "
        "A sessão pode não existir ou ter expirado."
    )
    if host == "imo.org" or host.endswith(".imo.org"):
        msg += " Rode scripts/imodocs_login.py para renovar a sessão do IMODOCS."
    return msg


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    raw = str(value).strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        seconds = (dt - datetime.now(UTC)).total_seconds()
    return min(max(0.0, seconds), _MAX_RETRY_AFTER)


def _status_error(url: str, response) -> DownloadHTTPError | AuthenticationRequiredError:
    status = response.status_code
    safe_url = _display_url(url)
    if status in (401, 403):
        return AuthenticationRequiredError(_auth_required_message(url))
    if status in (404, 410):
        return ResourceNotFoundError(status, safe_url)
    if status == 429:
        return RateLimitError(
            status,
            safe_url,
            retry_after=_parse_retry_after(response.headers.get("retry-after")),
        )
    if status >= 500 or status == 408:
        return ServerError(
            status,
            safe_url,
            retry_after=_parse_retry_after(response.headers.get("retry-after")),
        )
    return PermanentHTTPError(status, safe_url)


def _request_headers(url: str, session: HttpSession | None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    if session is not None:
        # headers_for inclui Cookie (valor sensível); nunca logar o retorno.
        headers.update(session.headers_for(url))
    return headers


async def _refresh_session(session: HttpSession) -> bool:
    """Tenta renovar cookies da sessão sem expor segredo em log."""
    try:
        ok = await session.refresh_cookies()
    except AuthenticationRequiredError:
        raise
    except Exception as exc:
        # Só o tipo do erro: mensagens de login podem conter URL/dados da sessão.
        logger.warning("Falha ao renovar sessão de %s: %s", session.domain, type(exc).__name__)
        return False
    if not ok:
        logger.warning("Renovação da sessão de %s não gerou cookies válidos", session.domain)
    else:
        logger.info("Sessão HTTP de %s renovada", session.domain)
    return ok


async def download(url: str) -> bytes:
    """Fetch the raw content of a URL with automatic retry.

    PDFs são reconhecidos por assinatura/magic bytes (``%PDF-``), não só pela
    extensão. Erros permanentes (URL não pública, conteúdo grande demais,
    autenticação exigida, PDF inválido, 404/4xx) são propagados sem repetição;
    429/5xx e falhas transitórias de rede têm retry com backoff.
    """
    if _is_pdf_url(url):
        return await _with_retries(_download_file, url)

    session = get_session(url)
    probe_http = session is not None or _looks_like_file_endpoint(url)
    if not probe_http:
        return await _with_retries(_download_html, url)

    try:
        return await _with_retries(_download_file, url)
    except NotPDFContentError:
        # Endpoint sem extensão devolveu HTML: renderiza no browser como antes.
        return await _with_retries(_download_html, url)


async def _with_retries(operation, url: str) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return await operation(url)
        except (
            UnsafeURLError,
            DownloadTooLargeError,
            TooManyRedirectsError,
            AuthenticationRequiredError,
            ResourceNotFoundError,
            PermanentHTTPError,
            InvalidPDFError,
        ):
            raise
        except DownloadHTTPError as exc:
            last_exc = exc
            delay = exc.retry_after if exc.retry_after is not None else float(attempt * 2)
        except Exception as exc:
            last_exc = exc
            delay = float(attempt * 2)

        if attempt < MAX_RETRIES:
            logger.warning(
                "Download tentativa %d/%d falhou para %s: %s — retry em %.1fs",
                attempt,
                MAX_RETRIES,
                _display_url(url),
                last_exc,
                delay,
            )
            await asyncio.sleep(delay)
        else:
            logger.error(
                "Download falhou após %d tentativas para %s: %s",
                MAX_RETRIES,
                _display_url(url),
                last_exc,
            )
    raise last_exc  # type: ignore[misc]


async def _stream_bytes(
    url: str, limit: int, timeout: float
) -> tuple[bytes, str | None, str | None]:
    """GET em streaming com guard de SSRF, redirects manuais e limite de bytes.

    Para requisições autenticadas, aplica cookies/headers apenas ao domínio da
    sessão, revalida sessão expirada, tenta renovar uma vez em 401/403 e nunca
    envia os cookies para outro domínio após redirecionamento.
    """
    import httpx

    validate_public_url(url)
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        validate_public_url(current)  # revalida cada salto de redirect
        session = get_session(current)
        refreshed = False
        if session is not None and not session.has_valid_cookies():
            refreshed = True
            await _refresh_session(session)
            if not session.has_valid_cookies():
                raise AuthenticationRequiredError(_auth_required_message(current))

        while True:
            headers = _request_headers(current, session)
            try:
                # Client por salto/credencial: headers nunca vazam entre domínios.
                async with (
                    httpx.AsyncClient(headers=headers, follow_redirects=False) as client,
                    client.stream("GET", current, timeout=timeout) as resp,
                ):
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise TooManyRedirectsError(
                                f"redirect sem Location em {_display_url(current)}"
                            )
                        current = urljoin(current, location)
                        break

                    if resp.status_code >= 400:
                        raise _status_error(current, resp)

                    declared = resp.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > limit:
                        raise DownloadTooLargeError(
                            f"conteúdo declarado ({declared} bytes) excede "
                            f"o limite de {limit} bytes"
                        )

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise DownloadTooLargeError(
                                f"conteúdo excede o limite de {limit} bytes"
                            )
                        chunks.append(chunk)
                    return (
                        b"".join(chunks),
                        getattr(resp, "encoding", None),
                        resp.headers.get("content-type"),
                    )
            except AuthenticationRequiredError:
                can_refresh = session is not None and session.refresh is not None and not refreshed
                if not can_refresh:
                    raise
                refreshed = True
                await _refresh_session(session)
                if not session.has_valid_cookies():
                    raise AuthenticationRequiredError(_auth_required_message(current)) from None
                session = get_session(current) or session

    raise TooManyRedirectsError(f"mais de {MAX_REDIRECTS} redirecionamentos em {_display_url(url)}")


async def _download_file(url: str) -> bytes:
    data, _, content_type = await _stream_bytes(url, max_download_bytes(), download_timeout())
    validate_pdf(data, content_type)
    return data


async def fetch_text(url: str, timeout: float = 60.0) -> str:
    """Baixa um recurso textual (sitemap/RSS) com o mesmo guard do downloader."""
    data, encoding, _ = await _stream_bytes(url, max_download_bytes(), timeout)
    return data.decode(encoding or "utf-8", errors="replace")


async def _download_html(url: str) -> bytes:
    from core.browser import get_browser

    validate_public_url(url)
    async with get_browser() as page:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        status = getattr(response, "status", None)
        if isinstance(status, int) and status >= 400:
            # Página de erro (404, bloqueio/Cloudflare...) não é documento:
            # antes era salva, enfileirada e enviada à IA gastando cota.
            headers = getattr(response, "headers", None)
            fake = SimpleNamespace(
                status_code=status, headers=headers if isinstance(headers, dict) else {}
            )
            raise _status_error(url, fake)
        final_url = getattr(page, "url", "") or ""
        if final_url and final_url != "about:blank":
            validate_public_url(final_url)  # redirect final também precisa ser público
        html = await page.content()

    data = html.encode("utf-8")
    limit = max_html_bytes()
    if len(data) > limit:
        raise DownloadTooLargeError(f"HTML excede o limite de {limit} bytes")
    return data
