"""Document downloader with retry logic and shared browser pool."""

from __future__ import annotations

import asyncio
import os
from urllib.parse import urljoin

from core.config import load_env, logger
from core.net_guard import UnsafeURLError, validate_public_url

MAX_RETRIES = 3
MAX_REDIRECTS = 5


class DownloadTooLargeError(ValueError):
    """Conteúdo excede o limite configurado — não adianta repetir."""


class TooManyRedirectsError(ValueError):
    """Redirecionamentos em excesso (ou sem Location)."""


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


async def download(url: str) -> bytes:
    """Fetch the raw content of a URL with automatic retry.

    Retries up to MAX_RETRIES times on transient failures. Erros permanentes
    (URL não pública, conteúdo grande demais, redirecionamentos demais) são
    propagados imediatamente, sem repetição.
    """
    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            if url.lower().endswith(".pdf"):
                return await _download_file(url)
            return await _download_html(url)
        except (UnsafeURLError, DownloadTooLargeError, TooManyRedirectsError):
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < MAX_RETRIES:
                logger.warning(
                    "Download tentativa %d/%d falhou: %s — retry em %ds",
                    attempt,
                    MAX_RETRIES,
                    exc,
                    attempt * 2,
                )
                await asyncio.sleep(attempt * 2)
            else:
                logger.error("Download falhou após %d tentativas: %s", MAX_RETRIES, exc)
    raise last_exc  # type: ignore[misc]


async def _stream_bytes(url: str, limit: int, timeout: float) -> tuple[bytes, str | None]:
    """GET em streaming com guard de SSRF, redirects manuais e limite de bytes."""
    import httpx

    validate_public_url(url)
    headers = {"User-Agent": "regulatory-pipeline/1.0"}

    async with httpx.AsyncClient(headers=headers, follow_redirects=False) as client:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            validate_public_url(current)  # revalida cada salto de redirect
            async with client.stream("GET", current, timeout=timeout) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        raise TooManyRedirectsError(f"redirect sem Location em {current}")
                    current = urljoin(current, location)
                    continue

                resp.raise_for_status()
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > limit:
                    raise DownloadTooLargeError(
                        f"conteúdo declarado ({declared} bytes) excede o limite de {limit} bytes"
                    )

                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise DownloadTooLargeError(f"conteúdo excede o limite de {limit} bytes")
                    chunks.append(chunk)
                return b"".join(chunks), getattr(resp, "encoding", None)

    raise TooManyRedirectsError(f"mais de {MAX_REDIRECTS} redirecionamentos em {url}")


async def _download_file(url: str) -> bytes:
    timeout = float(os.environ.get("DOWNLOAD_TIMEOUT", "120"))
    data, _ = await _stream_bytes(url, max_download_bytes(), timeout)
    return data


async def fetch_text(url: str, timeout: float = 60.0) -> str:
    """Baixa um recurso textual (sitemap/RSS) com o mesmo guard do downloader."""
    data, encoding = await _stream_bytes(url, max_download_bytes(), timeout)
    return data.decode(encoding or "utf-8", errors="replace")


async def _download_html(url: str) -> bytes:
    from core.browser import get_browser

    validate_public_url(url)
    async with get_browser() as page:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        final_url = getattr(page, "url", "") or ""
        if final_url and final_url != "about:blank":
            validate_public_url(final_url)  # redirect final também precisa ser público
        html = await page.content()

    data = html.encode("utf-8")
    limit = max_html_bytes()
    if len(data) > limit:
        raise DownloadTooLargeError(f"HTML excede o limite de {limit} bytes")
    return data
