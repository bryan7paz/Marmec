"""Tests for core/net_guard.py (SSRF) and downloader safeguards."""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager

import pytest
from core.net_guard import UnsafeURLError, is_allowed_browser_url, validate_public_url

PUBLIC_IP = "93.184.216.34"


def _fake_getaddrinfo(ip: str = PUBLIC_IP):
    def _resolver(host, port, *args, **kwargs):
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, port or 443, 0, 0) if family == socket.AF_INET6 else (ip, port or 443)
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    return _resolver


class TestValidatePublicURL:
    @pytest.mark.parametrize(
        "url",
        [
            "ftp://example.com/file",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "http://",
            "not-a-url",
        ],
    )
    def test_rejects_bad_scheme_or_missing_host(self, url):
        with pytest.raises(UnsafeURLError):
            validate_public_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8000/admin",
            "http://localhost/",
            "http://10.0.0.1/",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://172.16.0.1/",
            "http://100.64.0.1/",
            "http://[::1]/",
            "http://0.0.0.0/",
        ],
    )
    def test_rejects_private_and_reserved_destinations(self, url):
        with pytest.raises(UnsafeURLError):
            validate_public_url(url)

    def test_accepts_public_literal_ip(self):
        assert validate_public_url("https://93.184.216.34/doc.pdf")

    def test_accepts_public_hostname(self, monkeypatch):
        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        assert validate_public_url("https://example.com/a?b=1") == "https://example.com/a?b=1"

    def test_rejects_hostname_resolving_to_private_ip(self, monkeypatch):
        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo("10.0.0.5"))
        with pytest.raises(UnsafeURLError):
            validate_public_url("https://intranet.example/")

    def test_rejects_when_any_resolved_ip_is_private(self, monkeypatch):
        public = _fake_getaddrinfo(PUBLIC_IP)(None, 443, None, None)
        private = _fake_getaddrinfo("10.0.0.5")(None, 443, None, None)
        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", lambda *a, **k: public + private)
        with pytest.raises(UnsafeURLError):
            validate_public_url("https://mixed.example/")

    def test_rejects_unresolved_host(self, monkeypatch):
        def boom(*args, **kwargs):
            raise socket.gaierror("no dns")

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", boom)
        with pytest.raises(UnsafeURLError):
            validate_public_url("https://does-not-resolve.example/")

    def test_browser_url_allows_internal_schemes_only(self):
        assert is_allowed_browser_url("about:blank") is True
        assert is_allowed_browser_url("data:image/png;base64,AAAA") is True
        assert is_allowed_browser_url("file:///c:/windows/win.ini") is False
        assert is_allowed_browser_url("http://127.0.0.1/") is False

    def test_private_network_requires_explicit_opt_in(self, monkeypatch):
        monkeypatch.setattr("core.net_guard._private_network_allowed", lambda: True)
        assert validate_public_url("http://127.0.0.1:9000/dev") == "http://127.0.0.1:9000/dev"


class _FakeStreamResponse:
    def __init__(self, status_code=200, headers=None, chunks=(b"abc",)):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = list(chunks)
        self.is_redirect = status_code in (301, 302, 303, 307, 308)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _FakeAsyncClient:
    def __init__(self, responses, requested):
        self._responses = responses
        self._requested = requested

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, method, url, timeout=None):
        self._requested.append(url)
        return self._responses[url]


class TestDownloaderGuards:
    def test_redirect_to_private_is_blocked_before_request(self, monkeypatch):
        import httpx
        from crawler.downloader import _download_file

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        requested: list[str] = []
        responses = {
            "https://public.example/a.pdf": _FakeStreamResponse(
                302, {"location": "http://127.0.0.1/secret"}
            ),
        }
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: _FakeAsyncClient(responses, requested)
        )

        with pytest.raises(UnsafeURLError):
            asyncio.run(_download_file("https://public.example/a.pdf"))

        # A URL privada nunca chegou a ser requisitada
        assert requested == ["https://public.example/a.pdf"]

    def test_redirect_to_public_is_followed(self, monkeypatch):
        import httpx
        from crawler.downloader import _download_file

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        requested: list[str] = []
        responses = {
            "https://public.example/a.pdf": _FakeStreamResponse(
                302, {"location": "https://cdn.example/b.pdf"}
            ),
            "https://cdn.example/b.pdf": _FakeStreamResponse(
                200, chunks=[b"%PDF-1.4\n", b"%%EOF\n"]
            ),
        }
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: _FakeAsyncClient(responses, requested)
        )

        data = asyncio.run(_download_file("https://public.example/a.pdf"))
        assert data == b"%PDF-1.4\n%%EOF\n"
        assert requested == ["https://public.example/a.pdf", "https://cdn.example/b.pdf"]

    def test_download_size_limit_enforced(self, monkeypatch):
        import httpx
        from crawler.downloader import DownloadTooLargeError, _download_file

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        monkeypatch.setattr("crawler.downloader.max_download_bytes", lambda: 5)
        requested: list[str] = []
        responses = {
            "https://public.example/a.pdf": _FakeStreamResponse(200, chunks=[b"1234", b"56"]),
        }
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: _FakeAsyncClient(responses, requested)
        )

        with pytest.raises(DownloadTooLargeError):
            asyncio.run(_download_file("https://public.example/a.pdf"))

    def test_declared_content_length_limit(self, monkeypatch):
        import httpx
        from crawler.downloader import DownloadTooLargeError, _download_file

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        monkeypatch.setattr("crawler.downloader.max_download_bytes", lambda: 5)
        requested: list[str] = []
        responses = {
            "https://public.example/a.pdf": _FakeStreamResponse(
                200, headers={"content-length": "999"}, chunks=[b"abc"]
            ),
        }
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: _FakeAsyncClient(responses, requested)
        )

        with pytest.raises(DownloadTooLargeError):
            asyncio.run(_download_file("https://public.example/a.pdf"))

    def test_permanent_error_is_not_retried(self, monkeypatch):
        from crawler import downloader

        calls = 0

        async def _raise(url):
            nonlocal calls
            calls += 1
            raise UnsafeURLError("bloqueada")

        monkeypatch.setattr(downloader, "_download_file", _raise)
        with pytest.raises(UnsafeURLError):
            asyncio.run(downloader.download("https://evil.example/a.pdf"))
        assert calls == 1

    def test_html_final_url_redirect_to_private_is_blocked(self, monkeypatch):
        import core.browser
        from crawler.downloader import _download_html

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())

        class _Page:
            url = "http://127.0.0.1/admin"

            async def goto(self, *args, **kwargs):
                pass

            async def content(self):
                return "<html>ok</html>"

        @asynccontextmanager
        async def _fake_browser():
            yield _Page()

        monkeypatch.setattr(core.browser, "get_browser", _fake_browser)

        with pytest.raises(UnsafeURLError):
            asyncio.run(_download_html("https://public.example/page"))

    def test_html_size_limit(self, monkeypatch):
        import core.browser
        from crawler.downloader import DownloadTooLargeError, _download_html

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        monkeypatch.setattr("crawler.downloader.max_html_bytes", lambda: 4)

        class _Page:
            url = "https://public.example/page"

            async def goto(self, *args, **kwargs):
                pass

            async def content(self):
                return "<html>too big</html>"

        @asynccontextmanager
        async def _fake_browser():
            yield _Page()

        monkeypatch.setattr(core.browser, "get_browser", _fake_browser)

        with pytest.raises(DownloadTooLargeError):
            asyncio.run(_download_html("https://public.example/page"))


class TestSitemapGuard:
    def test_fetch_text_blocks_redirect_to_private(self, monkeypatch):
        import httpx
        from crawler.downloader import fetch_text

        monkeypatch.setattr("core.net_guard.socket.getaddrinfo", _fake_getaddrinfo())
        requested: list[str] = []
        responses = {
            "https://public.example/sitemap.xml": _FakeStreamResponse(
                302, {"location": "http://169.254.169.254/latest/meta-data/"}
            ),
        }
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: _FakeAsyncClient(responses, requested)
        )

        with pytest.raises(UnsafeURLError):
            asyncio.run(fetch_text("https://public.example/sitemap.xml"))

        assert requested == ["https://public.example/sitemap.xml"]

    def test_sitemap_spider_uses_guarded_fetch(self, monkeypatch):
        import crawler.spiders.sitemap as sm

        calls: list[str] = []

        async def fake_fetch(url, timeout=60.0):
            calls.append(url)
            return (
                "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
                "<url><loc>https://public.example/norma-1.pdf</loc></url>"
                "</urlset>"
            )

        monkeypatch.setattr("crawler.downloader.fetch_text", fake_fetch)
        spider = sm.SitemapSpider({"id": "pub", "url": "https://public.example/sitemap.xml"})
        items = asyncio.run(spider.fetch_items())
        assert calls == ["https://public.example/sitemap.xml"]
        assert [i.url for i in items] == ["https://public.example/norma-1.pdf"]
