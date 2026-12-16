"""Sessão HTTP autenticada (IMODOCS), downloader resiliente e detecção de PDF."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from pathlib import Path

import pytest
from crawler import auth_session, downloader
from crawler.auth_session import (
    AuthenticationRequiredError,
    Cookie,
    HttpSession,
    clear_sessions,
    get_session,
    register_session,
)
from crawler.downloader import (
    InvalidPDFError,
    NotPDFContentError,
    RateLimitError,
    ResourceNotFoundError,
    ServerError,
    download,
    validate_pdf,
)
from crawler.downloader import _download_file as download_file

PUBLIC_IP = "93.184.216.34"
VALID_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


@pytest.fixture(autouse=True)
def _clean_sessions():
    clear_sessions()
    yield
    clear_sessions()


def _fake_getaddrinfo(ip: str = PUBLIC_IP):
    def _resolver(host, port, *args, **kwargs):
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, port or 443, 0, 0) if family == socket.AF_INET6 else (ip, port or 443)
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    return _resolver


def _future() -> float:
    return time.time() + 3600


def _past() -> float:
    return time.time() - 60


class _FakeStreamResponse:
    def __init__(self, status_code=200, headers=None, chunks=(VALID_PDF,)):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = list(chunks)
        self.encoding = "utf-8"
        self.is_redirect = status_code in (301, 302, 303, 307, 308)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _FakeHTTP:
    """Simula httpx.AsyncClient registrando headers de cada requisição."""

    def __init__(self, responses: dict[str, list[_FakeStreamResponse]]):
        self.responses = {url: list(items) for url, items in responses.items()}
        self.requests: list[dict] = []

    def client(self, **kwargs):
        http = self
        headers = dict(kwargs.get("headers") or {})

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def stream(self, method, url, timeout=None):
                http.requests.append({"method": method, "url": url, "headers": headers})
                queue = http.responses.get(url)
                if not queue:
                    raise AssertionError(f"requisição inesperada: {url}")
                response = queue.pop(0) if len(queue) > 1 else queue[0]
                return response

        return _Client()


def _install_http(monkeypatch, responses):
    import httpx

    http = _FakeHTTP(responses)
    monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
    monkeypatch.setattr(httpx, "AsyncClient", http.client)
    return http


def _pdf_ok() -> _FakeStreamResponse:
    return _FakeStreamResponse(200, {"content-type": "application/pdf"}, [VALID_PDF])


class TestAuthSession:
    def test_cookie_domain_path_secure_e_expiracao(self):
        sess = HttpSession(
            domain="docs.imo.org",
            cookies=[
                Cookie("sid", "abc", domain=".imo.org", path="/en", secure=True),
                Cookie("old", "x", domain="docs.imo.org", expires=_past()),
                Cookie("other", "y", domain="other.example"),
            ],
            headers={"Referer": "https://docs.imo.org/en"},
        )
        assert sess.cookie_header("https://docs.imo.org/en/Search") == "sid=abc"
        # path boundary: /en não vale para /english
        assert sess.cookie_header("https://docs.imo.org/english") is None
        # secure não vai em HTTP
        assert sess.cookie_header("http://docs.imo.org/en/Search") is None
        # domínio diferente não recebe nada
        assert sess.cookie_header("https://cdn.example/doc.pdf") is None
        # valor/headers nunca aparecem no repr
        text = repr(sess)
        assert "abc" not in text
        assert "Referer" not in text
        assert "secret" not in text

    def test_headers_preservados_sem_headers_proibidos(self, caplog):
        register_session(
            "https://docs.imo.org",
            [{"name": "sid", "value": "TOPSECRET", "domain": "docs.imo.org"}],
            headers={
                "Referer": "https://docs.imo.org/en",
                "X-Custom": "1",
                "Cookie": "injetado=1",
                "Host": "evil.example",
                "Bad\r\nHeader": "x",
            },
        )
        sess = get_session("https://docs.imo.org/en/Search")
        assert sess is not None
        headers = sess.headers_for("https://docs.imo.org/en/Search")
        assert headers["Referer"] == "https://docs.imo.org/en"
        assert headers["X-Custom"] == "1"
        assert headers["Cookie"] == "sid=TOPSECRET"
        assert "Host" not in headers
        assert "Bad\r\nHeader" not in headers
        assert "TOPSECRET" not in caplog.text

    def test_sessao_mais_especifica_vence(self):
        register_session("https://imo.org", [{"name": "a", "value": "1"}])
        register_session("https://docs.imo.org", [{"name": "b", "value": "2"}])
        sess = get_session("https://docs.imo.org/en")
        assert sess is not None and sess.domain == "docs.imo.org"
        assert get_session("https://cdn.example") is None

    def test_refresh_cookies_atualiza_sessao(self):
        calls = 0

        async def refresh():
            nonlocal calls
            calls += 1
            return [{"name": "sid", "value": "novo", "expires": _future()}]

        sess = HttpSession(
            domain="docs.imo.org",
            cookies=[Cookie("sid", "velho", expires=_past())],
            refresh=refresh,
        )
        assert not sess.has_valid_cookies()
        assert asyncio.run(sess.refresh_cookies()) is True
        assert calls == 1
        assert sess.cookie_header("https://docs.imo.org/en") == "sid=novo"


class TestAuthenticatedDownload:
    def test_cookies_e_headers_so_no_dominio_da_sessao(self, monkeypatch, caplog):
        register_session(
            "https://public.example",
            [
                {
                    "name": "sid",
                    "value": "S3CR3T",
                    "domain": "public.example",
                    "path": "/",
                    "secure": True,
                    "expires": _future(),
                }
            ],
            headers={"Referer": "https://public.example/app"},
        )
        http = _install_http(
            monkeypatch,
            {
                "https://public.example/a.pdf": [
                    _FakeStreamResponse(302, {"location": "https://cdn.example/b.pdf"})
                ],
                "https://cdn.example/b.pdf": [_pdf_ok()],
            },
        )

        data = asyncio.run(download_file("https://public.example/a.pdf"))

        assert data == VALID_PDF
        assert len(http.requests) == 2
        first, second = http.requests
        assert first["headers"]["Cookie"] == "sid=S3CR3T"
        assert first["headers"]["Referer"] == "https://public.example/app"
        # Redirect para outro domínio NÃO recebe cookies/headers da sessão
        assert "Cookie" not in second["headers"]
        assert "Referer" not in second["headers"]
        # Segredos nunca aparecem em log
        assert "S3CR3T" not in caplog.text

    def test_cookie_expirado_renova_antes_da_requisicao(self, monkeypatch):
        refresh_calls = 0

        async def refresh():
            nonlocal refresh_calls
            refresh_calls += 1
            return [
                {
                    "name": "sid",
                    "value": "RENOVADO",
                    "domain": "public.example",
                    "expires": _future(),
                }
            ]

        register_session(
            "https://public.example",
            [{"name": "sid", "value": "VELHO", "domain": "public.example", "expires": _past()}],
            refresh=refresh,
        )
        http = _install_http(monkeypatch, {"https://public.example/a.pdf": [_pdf_ok()]})

        data = asyncio.run(download_file("https://public.example/a.pdf"))

        assert data == VALID_PDF
        assert refresh_calls == 1
        assert len(http.requests) == 1
        assert http.requests[0]["headers"]["Cookie"] == "sid=RENOVADO"

    def test_cookie_expirado_sem_refresh_pede_auth(self, monkeypatch):
        register_session(
            "https://docs.imo.org",
            [{"name": "sid", "value": "x", "domain": "docs.imo.org", "expires": _past()}],
        )
        http = _install_http(monkeypatch, {"https://docs.imo.org/a.pdf": [_pdf_ok()]})

        with pytest.raises(AuthenticationRequiredError, match="imodocs_login"):
            asyncio.run(download_file("https://docs.imo.org/a.pdf"))

        assert http.requests == []

    def test_401_renova_e_repetiza_uma_vez(self, monkeypatch):
        refresh_calls = 0

        async def refresh():
            nonlocal refresh_calls
            refresh_calls += 1
            return [
                {
                    "name": "sid",
                    "value": "NOVO",
                    "domain": "docs.imo.org",
                    "expires": _future(),
                }
            ]

        register_session(
            "https://docs.imo.org",
            [
                {
                    "name": "sid",
                    "value": "ANTIGO",
                    "domain": "docs.imo.org",
                    "expires": _future(),
                }
            ],
            refresh=refresh,
        )
        http = _install_http(
            monkeypatch,
            {
                "https://docs.imo.org/a.pdf": [
                    _FakeStreamResponse(401),
                    _FakeStreamResponse(200, {"content-type": "application/pdf"}, [VALID_PDF]),
                ]
            },
        )

        data = asyncio.run(download_file("https://docs.imo.org/a.pdf"))

        assert data == VALID_PDF
        assert refresh_calls == 1
        assert [r["headers"]["Cookie"] for r in http.requests] == ["sid=ANTIGO", "sid=NOVO"]

    def test_403_persistente_pede_nova_autenticacao(self, monkeypatch):
        refresh_calls = 0

        async def refresh():
            nonlocal refresh_calls
            refresh_calls += 1
            return [{"name": "sid", "value": "NOVO", "domain": "docs.imo.org"}]

        register_session(
            "https://docs.imo.org",
            [{"name": "sid", "value": "ANTIGO", "domain": "docs.imo.org"}],
            refresh=refresh,
        )
        http = _install_http(
            monkeypatch,
            {"https://docs.imo.org/a.pdf": [_FakeStreamResponse(403)]},
        )

        with pytest.raises(AuthenticationRequiredError, match=r"scripts/imodocs_login\.py"):
            asyncio.run(download_file("https://docs.imo.org/a.pdf"))

        assert refresh_calls == 1
        assert len(http.requests) == 2

    def test_refresh_que_falha_vira_auth_required_sem_retry(self, monkeypatch, caplog):
        async def broken_refresh():
            raise RuntimeError("CAPTCHA resolver com senha secreta")

        register_session(
            "https://docs.imo.org",
            [{"name": "sid", "value": "S3CR3T", "domain": "docs.imo.org", "expires": _past()}],
            refresh=broken_refresh,
        )
        http = _install_http(monkeypatch, {"https://docs.imo.org/a.pdf": [_pdf_ok()]})

        with pytest.raises(AuthenticationRequiredError, match="imodocs_login"):
            asyncio.run(download_file("https://docs.imo.org/a.pdf"))

        assert http.requests == []
        assert "S3CR3T" not in caplog.text
        assert "senha secreta" not in caplog.text


class TestHTTPStatusHandling:
    def test_404_e_permanente_nao_retenta(self, monkeypatch):
        import httpx

        sleep_calls: list[float] = []

        async def fake_sleep(delay):
            sleep_calls.append(delay)

        http = _FakeHTTP({"https://public.example/a.pdf": [_FakeStreamResponse(404)]})
        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        monkeypatch.setattr(httpx, "AsyncClient", http.client)
        monkeypatch.setattr("crawler.downloader.asyncio.sleep", fake_sleep)

        with pytest.raises(ResourceNotFoundError) as exc:
            asyncio.run(download("https://public.example/a.pdf"))

        assert exc.value.status_code == 404
        assert len(http.requests) == 1
        assert sleep_calls == []

    def test_429_respeita_retry_after(self, monkeypatch):
        import httpx

        sleep_calls: list[float] = []

        async def fake_sleep(delay):
            sleep_calls.append(delay)

        http = _FakeHTTP(
            {
                "https://public.example/a.pdf": [
                    _FakeStreamResponse(429, {"retry-after": "0.5"}),
                    _pdf_ok(),
                ]
            }
        )
        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        monkeypatch.setattr(httpx, "AsyncClient", http.client)
        monkeypatch.setattr("crawler.downloader.asyncio.sleep", fake_sleep)

        data = asyncio.run(download("https://public.example/a.pdf"))

        assert data == VALID_PDF
        assert len(http.requests) == 2
        assert sleep_calls == [0.5]

    def test_5xx_esgota_tentativas_com_backoff(self, monkeypatch):
        import httpx

        sleep_calls: list[float] = []

        async def fake_sleep(delay):
            sleep_calls.append(delay)

        http = _FakeHTTP({"https://public.example/a.pdf": [_FakeStreamResponse(503)]})
        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        monkeypatch.setattr(httpx, "AsyncClient", http.client)
        monkeypatch.setattr("crawler.downloader.asyncio.sleep", fake_sleep)

        with pytest.raises(ServerError) as exc:
            asyncio.run(download("https://public.example/a.pdf"))

        assert exc.value.status_code == 503
        assert len(http.requests) == 3
        assert sleep_calls == [2.0, 4.0]

    def test_rate_limit_error_expoe_status(self):
        err = RateLimitError(429, "https://x/a.pdf", retry_after=3.0)
        assert err.status_code == 429
        assert err.retry_after == 3.0


class TestPDFDetection:
    def test_validate_pdf(self):
        validate_pdf(VALID_PDF, "application/pdf; charset=binary")
        validate_pdf(VALID_PDF, None)
        validate_pdf(VALID_PDF, "application/octet-stream")
        with pytest.raises(NotPDFContentError):
            validate_pdf(b"<html>login</html>", "text/html")
        with pytest.raises(InvalidPDFError):
            validate_pdf(b"%PDF-1.4", "application/pdf")
        with pytest.raises(InvalidPDFError):
            validate_pdf(VALID_PDF, "text/html")

    def test_download_detecta_pdf_em_url_sem_extensao(self, monkeypatch):
        http = _install_http(monkeypatch, {"https://public.example/document/123": [_pdf_ok()]})

        data = asyncio.run(download("https://public.example/document/123"))

        assert data == VALID_PDF
        assert http.requests[0]["url"] == "https://public.example/document/123"

    def test_pdf_com_query_string_e_reconhecido(self, monkeypatch):
        _install_http(
            monkeypatch,
            {"https://public.example/a.pdf?token=segredo123": [_pdf_ok()]},
        )

        data = asyncio.run(download("https://public.example/a.pdf?token=segredo123"))

        assert data == VALID_PDF

    def test_url_pdf_com_html_de_login_e_rejeitada(self, monkeypatch):
        _install_http(
            monkeypatch,
            {
                "https://docs.imo.org/a.pdf": [
                    _FakeStreamResponse(200, {"content-type": "text/html"}, [b"<html>login</html>"])
                ]
            },
        )

        with pytest.raises(NotPDFContentError):
            asyncio.run(download("https://docs.imo.org/a.pdf"))

    def test_endpoint_sem_extensao_html_cai_para_browser(self, monkeypatch):
        _install_http(
            monkeypatch,
            {
                "https://public.example/document/123": [
                    _FakeStreamResponse(200, {"content-type": "text/html"}, [b"<html>x</html>"])
                ]
            },
        )
        calls: list[str] = []

        async def fake_html(url):
            calls.append(url)
            return b"<html>renderizado</html>"

        monkeypatch.setattr(downloader, "_download_html", fake_html)

        data = asyncio.run(download("https://public.example/document/123"))

        assert data == b"<html>renderizado</html>"
        assert calls == ["https://public.example/document/123"]

    def test_erro_nao_expõe_query_string_em_mensagem(self, monkeypatch):
        _install_http(
            monkeypatch,
            {"https://public.example/a.pdf?token=segredo123": [_FakeStreamResponse(404)]},
        )

        with pytest.raises(ResourceNotFoundError) as exc:
            asyncio.run(download("https://public.example/a.pdf?token=segredo123"))

        assert "segredo123" not in str(exc.value)

    def test_storage_enqueue_usa_magic_bytes(self, tmp_path, monkeypatch):
        from crawler import storage

        monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
        rec_pdf = storage.enqueue(
            {"title": "Norma sem extensão", "url": "https://x/document/1", "source_id": "s"},
            VALID_PDF,
        )
        assert Path(rec_pdf["local_path"]).suffix == ".pdf"
        assert rec_pdf["content_type"] == "pdf"

        rec_html = storage.enqueue(
            {"title": "Login", "url": "https://x/a.pdf", "source_id": "s"},
            b"<html>login</html>",
        )
        assert Path(rec_html["local_path"]).suffix == ".html"
        assert rec_html["content_type"] == "html"


class TestImodocsSessionSharing:
    def _adapter(self):
        from crawler.spiders.adapters.imodocs import ImodocsAdapter

        return ImodocsAdapter(
            {
                "id": "imodocs",
                "url": "https://docs.imo.org",
                "auth": {
                    "headers": {
                        "Referer": "https://docs.imo.org/en",
                        "Cookie": "nao_pode_sobrescrever=1",
                    }
                },
            }
        )

    def test_registra_cookies_e_headers_para_downloader(self, tmp_path):
        class _Context:
            async def cookies(self):
                return [
                    {
                        "name": "ASP.NET_SessionId",
                        "value": "abc123",
                        "domain": "docs.imo.org",
                        "path": "/",
                        "expires": _future(),
                    }
                ]

        class _Page:
            context = _Context()

        adapter = self._adapter()
        asyncio.run(
            adapter._register_http_session(
                _Page(),
                adapter.source["auth"],
                tmp_path / "state.json",
                "https://docs.imo.org/en/LogOn",
                "u",
                "p",
            )
        )
        sess = get_session("https://docs.imo.org/en/Search")
        assert sess is not None
        headers = sess.headers_for("https://docs.imo.org/en/Search")
        assert headers["Referer"] == "https://docs.imo.org/en"
        assert headers["Cookie"] == "ASP.NET_SessionId=abc123"

    def test_refresh_recarrega_arquivo_de_sessao_valido(self, tmp_path):
        state = tmp_path / "state.json"
        state.write_text(
            json.dumps(
                {
                    "cookies": [
                        {
                            "name": "sid",
                            "value": "renovado",
                            "domain": "docs.imo.org",
                            "expires": _future(),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        adapter = self._adapter()
        refresh = adapter._make_session_refresh(
            adapter.source["auth"], state, "https://docs.imo.org/en/LogOn", "u", "p"
        )
        cookies = asyncio.run(refresh())
        assert cookies[0]["name"] == "sid"

    def test_refresh_ignora_arquivo_com_mesmos_cookies_e_usa_browser(self, tmp_path, monkeypatch):
        register_session(
            "https://docs.imo.org",
            [{"name": "sid", "value": "igual", "domain": "docs.imo.org"}],
        )
        state = tmp_path / "state.json"
        state.write_text(
            json.dumps({"cookies": [{"name": "sid", "value": "igual", "domain": "docs.imo.org"}]}),
            encoding="utf-8",
        )

        class _Context:
            async def cookies(self):
                return [
                    {
                        "name": "sid",
                        "value": "renovado-no-browser",
                        "domain": "docs.imo.org",
                        "expires": _future(),
                    }
                ]

        class _Page:
            context = _Context()

        class _CM:
            async def __aenter__(self):
                return _Page()

            async def __aexit__(self, *exc):
                return False

        import core.browser
        from crawler.spiders.adapters.imodocs import ImodocsAdapter

        monkeypatch.setattr(core.browser, "get_browser", lambda storage_state=None: _CM())

        async def alive(self, page):
            return True

        monkeypatch.setattr(ImodocsAdapter, "_session_alive", alive)

        adapter = self._adapter()
        refresh = adapter._make_session_refresh(
            adapter.source["auth"], state, "https://docs.imo.org/en/LogOn", "u", "p"
        )
        cookies = asyncio.run(refresh())
        assert cookies[0]["value"] == "renovado-no-browser"

    def test_sem_cookies_nao_registra_sessao(self, tmp_path):
        class _Context:
            @staticmethod
            async def cookies():
                return []

        class _Page:
            context = _Context()

        adapter = self._adapter()
        asyncio.run(
            adapter._register_http_session(
                _Page(),
                adapter.source["auth"],
                tmp_path / "vazio.json",
                "https://docs.imo.org/en/LogOn",
                "u",
                "p",
            )
        )
        assert get_session("https://docs.imo.org") is None

    def test_auth_session_clear_e_idempotente(self):
        register_session("https://docs.imo.org", [{"name": "a", "value": "b"}])
        clear_sessions()
        assert auth_session.get_session("https://docs.imo.org") is None

    def test_http_403_mantem_mensagem_clara_para_imo(self, monkeypatch):
        # A mensagem específica do IMODOCS é montada no downloader.
        _install_http(
            monkeypatch,
            {"https://docs.imo.org/en/document/1": [_FakeStreamResponse(403)]},
        )
        with pytest.raises(AuthenticationRequiredError, match="imodocs_login"):
            asyncio.run(download_file("https://docs.imo.org/en/document/1"))
