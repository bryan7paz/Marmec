"""Tests for crawler/spiders/html_list.py."""

from __future__ import annotations

from crawler.spiders.html_list import HtmlListSpider


class TestHtmlListSpider:
    def _make_spider(self, **overrides) -> HtmlListSpider:
        source = {"id": "test", "url": "https://example.com/"}
        source.update(overrides.pop("source", {}))
        return HtmlListSpider(source=source, **overrides)

    def _items(self, spider: HtmlListSpider, html: str):
        items, _stats = spider._extract_links(html)
        return items

    def test_extract_links_basic(self):
        spider = self._make_spider()
        html = """
        <html><body>
        <a href="/doc1.pdf">Circular 001</a>
        <a href="/doc2.html">Resolution 002</a>
        <a href="/page">About</a>
        </body></html>
        """
        items = self._items(spider, html)
        urls = [i.url for i in items]
        assert "https://example.com/doc1.pdf" in urls
        assert "https://example.com/doc2.html" in urls

    def test_link_pattern_filters(self):
        spider = self._make_spider(
            source={"id": "test", "url": "https://example.com/", "link_pattern": r"\.pdf$"}
        )
        html = """
        <html><body>
        <a href="/doc1.pdf">Circular 001</a>
        <a href="/page.html">Page</a>
        <a href="/doc2.pdf">Resolution 002</a>
        </body></html>
        """
        items = self._items(spider, html)
        urls = [i.url for i in items]
        assert all(u.endswith(".pdf") for u in urls)
        assert len(urls) == 2

    def test_filters_keywords(self):
        spider = self._make_spider(
            source={"id": "test", "url": "https://example.com/", "filters": ["circular"]}
        )
        html = """
        <html><body>
        <a href="/c1.pdf">Circular 001</a>
        <a href="/r1.pdf">Resolution 001</a>
        </body></html>
        """
        items = self._items(spider, html)
        assert len(items) == 1
        assert "Circular" in items[0].title

    def test_no_duplicates(self):
        spider = self._make_spider()
        html = """
        <html><body>
        <a href="/doc.pdf">Doc</a>
        <a href="/doc.pdf">Doc Again</a>
        </body></html>
        """
        items = self._items(spider, html)
        assert len(items) == 1

    def test_empty_href_ignored(self):
        spider = self._make_spider()
        html = """
        <html><body>
        <a href="">Empty</a>
        <a>No href</a>
        <a href="/doc.pdf">Valid</a>
        </body></html>
        """
        items = self._items(spider, html)
        assert len(items) == 1

    def test_stats_keywords_and_blacklist(self):
        spider = self._make_spider()
        html = """
        <html><body>
        <a href="/norma.pdf">Norma 001</a>
        <a href="/edital.pdf">Edital 002</a>
        <a href="/sobre">Sobre</a>
        <a href="/ir-para">Ir para o conte\u00fado</a>
        </body></html>
        """
        items, stats = spider._extract_links(html)
        assert stats["total_links"] == 4
        assert stats["kept"] == 2
        assert stats["discarded_blacklist"] == 1  # "Ir para"
        assert stats["discarded_keywords"] == 1  # "Sobre"
        assert [i.title for i in items] == ["Norma 001", "Edital 002"]

    # ── Date extraction ────────────────────────────────────────────

    def _dates(self, html: str) -> list[str | None]:
        spider = self._make_spider()
        return [i.published_date for i in self._items(spider, html)]

    def test_date_from_anchor_text_iso(self):
        html = '<a href="/n.pdf">Norma 001 de 2024-05-15</a>'
        assert self._dates(html) == ["2024-05-15"]

    def test_date_from_anchor_text_br(self):
        html = '<a href="/n.pdf">Circular 001 de 15/05/2024</a>'
        assert self._dates(html) == ["2024-05-15"]

    def test_date_from_context_row(self):
        html = """
        <tr><td><a href="/n.pdf">Marine Notice 003</a></td>
            <td>10 May 2023</td></tr>
        """
        assert self._dates(html) == ["2023-05-10"]

    def test_date_from_context_pt_month(self):
        html = '<li><a href="/n.pdf">Norma 9</a> publicada em 3 de mar\u00e7o de 2024</li>'
        assert self._dates(html) == ["2024-03-03"]

    def test_date_from_url_path(self):
        html = '<a href="/2024/07/norma.pdf">Resolution 002</a>'
        assert self._dates(html) == ["2024-07-01"]

    def test_no_date_returns_none(self):
        html = '<a href="/n.pdf">Circular 004 sem data</a>'
        assert self._dates(html) == [None]

    def test_invalid_date_returns_none(self):
        html = '<a href="/n.pdf">Circular 32/13/2024</a>'
        assert self._dates(html) == [None]

    # ── Título quando o link é só "Download" ───────────────────────

    def test_generic_anchor_title_from_row(self):
        spider = self._make_spider()
        html = """
        <table><tr>
          <td>UR S1 Rev.1 Structural Strength</td>
          <td>19 Oct 2026</td>
          <td><a href="/media/s1.pdf">DOWNLOAD FILE .</a></td>
        </tr></table>
        """
        items = self._items(spider, html)
        assert len(items) == 1
        assert items[0].title.startswith("UR S1 Rev.1 Structural Strength")
        assert "DOWNLOAD FILE" not in items[0].title
        assert items[0].published_date == "2026-10-19"

    def test_generic_anchor_without_context_keeps_text(self):
        spider = self._make_spider()
        items = self._items(spider, '<div><a href="/x.pdf">Baixar</a></div>')
        assert [i.title for i in items] == ["Baixar"]

    def test_descriptive_anchor_title_untouched(self):
        spider = self._make_spider()
        html = """
        <tr><td><a href="/n.pdf">Norma 12 - Inspeção</a></td><td>01/11/2026</td></tr>
        """
        items = self._items(spider, html)
        assert items[0].title == "Norma 12 - Inspeção"

    # ── HTTP de erro nao pode virar "0 documentos" ─────────────────

    class _FakeResponse:
        def __init__(self, status: int) -> None:
            self.status = status

    class _FakePage:
        def __init__(self, status: int, html: str = "") -> None:
            self._status = status
            self._html = html

        async def goto(self, *args, **kwargs):
            return TestHtmlListSpider._FakeResponse(self._status)

        async def content(self) -> str:
            return self._html

    class _FakeBrowser:
        def __init__(self, page) -> None:
            self._page = page

        async def __aenter__(self):
            return self._page

        async def __aexit__(self, *exc):
            return False

    def _run_fetch(self, monkeypatch, page):
        import asyncio

        import core.browser

        monkeypatch.setattr(
            core.browser, "get_browser", lambda: TestHtmlListSpider._FakeBrowser(page)
        )
        return asyncio.run(self._make_spider().fetch_items())

    def test_http_404_raises_instead_of_zero_items(self, monkeypatch):
        import pytest

        page = self._FakePage(404, "<html><body><a href='/x.pdf'>x</a></body></html>")
        with pytest.raises(RuntimeError, match="HTTP 404"):
            self._run_fetch(monkeypatch, page)

    def test_http_403_mentions_anti_bot(self, monkeypatch):
        import pytest

        page = self._FakePage(403, "<html><body>Just a moment...</body></html>")
        with pytest.raises(RuntimeError, match="anti-bot"):
            self._run_fetch(monkeypatch, page)

    def test_http_200_still_extracts(self, monkeypatch):
        page = self._FakePage(200, '<a href="/norma.pdf">Norma 001</a>')
        items, stats = self._run_fetch(monkeypatch, page)
        assert [i.title for i in items] == ["Norma 001"]
        assert stats["kept"] == 1
