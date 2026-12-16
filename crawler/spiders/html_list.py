"""Generic HTML listing spider backed by Playwright.

Supports per-source config:
  - ``selector``:     CSS selector to scope the link search
  - ``filters``:      list of keywords the anchor text/url must contain
  - ``link_pattern``: regex pattern — only URLs matching this pattern are returned
"""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import urljoin

from core.config import logger

from .base import BaseSpider, Item


class HtmlListSpider(BaseSpider):
    """Loads a page and extracts candidate document links (pdf/html)."""

    # Máximo de seções seguidas quando a página é só um hub de navegação
    FOLLOW_MAX_SECTIONS = 12

    KEYWORDS = [
        # EN
        "circular",
        "resolution",
        "marine notice",
        "notice",
        "amendment",
        "update",
        # PT-BR
        "norma",
        "resolução",
        "resolucao",
        "circular",
        "portaria",
        "edital",
        "comunicado",
        "instrução normativa",
        "instrucao normativa",
        "np",
        "dpc",
        "aplic",
        "alteracao",
        "mmc",
    ]

    # Textos de navegação/chrome que nunca são documentos
    BLACKLIST = [
        "ir para",
        "compartilhe",
        "galeria de aplicativos",
        "abrir menu",
        "fechar menu",
    ]

    # Rótulos de ação que não identificam o documento (o nome está na linha)
    GENERIC_LABELS = {
        "download",
        "download file",
        "download pdf",
        "download document",
        "baixar",
        "baixar pdf",
        "baixar arquivo",
        "arquivo",
        "file",
        "pdf",
        "clique",
        "clique aqui",
        "click",
        "click here",
        "here",
        "link",
        "acesse",
        "acessar",
        "ver",
        "visualizar",
        "abrir",
        "open",
    }

    # ── Datas (nome do mês -> número, PT + EN, completo e abreviado) ──
    _MONTH_ALIASES = [
        ("jan", "janeiro", "january"),
        ("fev", "fevereiro", "february", "feb"),
        ("mar", "março", "marco", "march"),
        ("abr", "abril", "april"),
        ("mai", "maio", "may"),
        ("jun", "junho", "june"),
        ("jul", "julho", "july"),
        ("ago", "agosto", "august"),
        ("set", "setembro", "september", "sep"),
        ("out", "outubro", "october", "oct"),
        ("nov", "novembro", "november"),
        ("dez", "dezembro", "december", "dec"),
    ]
    _MONTHS: dict[str, int] = {
        alias: i for i, aliases in enumerate(_MONTH_ALIASES, 1) for alias in aliases
    }

    async def fetch_items(self) -> tuple[list[Item], dict[str, int]]:
        from core.browser import get_browser

        async with get_browser() as page:
            html = await self._load(page, self.url)
            items, stats = self._extract_links(html)
            if self._follow_depth() >= 1:
                items, stats = await self._follow_sections(page, items, stats)

        return items, stats

    async def _load(self, page, url: str) -> str:
        """Abre ``url`` e devolve o HTML; HTTP >= 400 vira erro explícito."""
        response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        status = response.status if response is not None else None
        if status is not None and status >= 400:
            hint = " (possível bloqueio anti-bot/Cloudflare)" if status in (403, 429) else ""
            raise RuntimeError(
                f"HTTP {status} ao abrir {url}{hint} — "
                "URL inválida, página removida ou acesso negado"
            )
        return await page.content()

    def _follow_depth(self) -> int:
        """Níveis extras de navegação (``follow_depth`` na fonte)."""
        try:
            return max(0, int(self.source.get("follow_depth") or 0))
        except (TypeError, ValueError):
            return 0

    def _is_section_url(self, url: str) -> bool:
        """Link de seção: mesmo site, HTML e diferente da página atual."""
        from urllib.parse import urlparse

        target = urlparse(url)
        base = urlparse(self.url)
        same_site = target.netloc.lower().removeprefix("www.") == base.netloc.lower().removeprefix(
            "www."
        )
        if not same_site or target.path.lower().endswith(".pdf"):
            return False
        return url.rstrip("/") != self.url.rstrip("/")

    async def _follow_sections(
        self,
        page,
        items: list[Item],
        stats: dict[str, int],
    ) -> tuple[list[Item], dict[str, int]]:
        """Troca links de seção pelos documentos encontrados dentro deles.

        Só expande quando a página não entregou nenhum documento (é um hub de
        navegação, ex.: MTE/Panamá). Assim uma listagem que já funciona não
        paga crawl extra.
        """
        sections = [i for i in items if self._is_section_url(i.url)]
        documents = [i for i in items if not self._is_section_url(i.url)]
        page_url = self.url.rstrip("/")
        # O link para a própria página (breadcrumb) não é documento
        documents = [i for i in documents if i.url.rstrip("/") != page_url]
        if documents or not sections:
            return items, stats

        stats = {**stats, "followed_sections": 0, "section_errors": 0}
        collected: dict[str, Item] = {}
        for section in sections[: self.FOLLOW_MAX_SECTIONS]:
            try:
                html = await self._load(page, section.url)
                sub_items, sub_stats = self._extract_links(html, base_url=section.url)
            except Exception as exc:
                stats["section_errors"] += 1
                logger.warning("Seção ignorada %s: %s", section.url, exc)
                continue

            stats["followed_sections"] += 1
            stats["total_links"] += sub_stats["total_links"]
            stats["discarded_blacklist"] += sub_stats["discarded_blacklist"]
            stats["discarded_keywords"] += sub_stats["discarded_keywords"]
            for item in sub_items:
                # Links de menu que voltam para a própria página (hub) não são documentos
                if item.url.rstrip("/") == page_url:
                    continue
                if item.url not in collected:
                    item.extra.setdefault("parent_url", section.url)
                    collected[item.url] = item

        stats["kept"] = len(collected)
        logger.info(
            "Seções seguidas: %d (erros: %d, documentos: %d)",
            stats["followed_sections"],
            stats["section_errors"],
            len(collected),
        )
        return list(collected.values()), stats

    def _extract_links(
        self, html: str, base_url: str | None = None
    ) -> tuple[list[Item], dict[str, int]]:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        base = base_url or self.url
        scope_selector = self.source.get("selector")
        root = soup
        if scope_selector:
            root = soup.select_one(scope_selector) or soup

        filters = self.source.get("filters") or []
        link_pattern = self.source.get("link_pattern")
        compiled_pattern = re.compile(link_pattern, re.IGNORECASE) if link_pattern else None

        items: list[Item] = []
        seen: set[str] = set()
        stats = {
            "total_links": 0,
            "discarded_blacklist": 0,
            "discarded_keywords": 0,
            "kept": 0,
        }

        for a in root.find_all("a", href=True):
            href = a["href"]
            if href.startswith(("#", "javascript:", "mailto:")):
                continue
            text = a.get_text(" ", strip=True) or ""
            full_url = urljoin(base, href)

            if not text or full_url in seen:
                continue
            stats["total_links"] += 1
            if any(b in f"{text} {full_url}".lower() for b in self.BLACKLIST):
                stats["discarded_blacklist"] += 1
                continue
            if filters and not any(f.lower() in f"{text} {full_url}".lower() for f in filters):
                continue
            if compiled_pattern and not compiled_pattern.search(full_url):
                continue
            if not self._is_candidate(text, full_url):
                stats["discarded_keywords"] += 1
                continue

            seen.add(full_url)
            stats["kept"] += 1
            items.append(
                Item(
                    title=self._anchor_title(a, text),
                    url=full_url,
                    published_date=self._extract_date(a, text, full_url),
                    source_id=self.source_id,
                )
            )
        return items, stats

    # ── Título do item ──────────────────────────────────────────────

    @classmethod
    def _is_generic_label(cls, text: str) -> bool:
        """``True`` para rótulos de ação (``DOWNLOAD FILE``, ``Baixar``)."""
        cleaned = re.sub(r"[^\wÀ-ÿ ]+", " ", text or "").lower()
        return " ".join(cleaned.split()) in cls.GENERIC_LABELS

    def _anchor_title(self, anchor, text: str) -> str:
        """Nome do documento, usando a linha quando o link é ``Baixar``.

        Portais de tabela (ex.: IACS) põem o nome na primeira célula e o link
        só com "download file"; nesse caso o título vem do contexto da linha,
        sem o rótulo do link.
        """
        if not self._is_generic_label(text):
            return text

        parent = anchor.find_parent(["tr", "li", "article", "div"])
        if parent is None:
            return text
        ctx = " ".join(parent.get_text(" ", strip=True).split())
        if not ctx or len(ctx) > 500:  # contexto grande = página inteira
            return text

        label = " ".join((text or "").split())
        if label and label in ctx:
            ctx = ctx.replace(label, " ", 1)
        title = " ".join(ctx.split()).strip(" .-\u2013\u2014|\u00b7")
        return title if len(title) >= 6 else text

    # ── Date extraction ─────────────────────────────────────────────

    def _extract_date(self, anchor, text: str, url: str) -> str | None:
        """Best-effort publication date (``AAAA-MM-DD``) for a link.

        Tries, in order: the anchor text, the surrounding row/card text,
        and finally the URL path (``/2024/05/...``). Returns ``None`` when
        no date is visible — such links are kept (analysis can't discard
        what the portal doesn't show).
        """
        found = self._find_date(text)
        if found:
            return found

        parent = anchor.find_parent(["tr", "li", "article", "div"])
        if parent is not None:
            ctx = parent.get_text(" ", strip=True)
            if len(ctx) <= 500:  # contexto grande = página inteira, ignora
                found = self._find_date(ctx)
                if found:
                    return found

        return self._find_date(url)

    def _find_date(self, text: str) -> str | None:
        """Parse the first valid date found in ``text``."""
        if not text:
            return None

        # AAAA-MM-DD / AAAA/MM/DD
        m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
        if m:
            iso = self._to_iso(m.group(1), m.group(2), m.group(3))
            if iso:
                return iso

        # DD/MM/AAAA (e variações . e -)
        m = re.search(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", text)
        if m:
            iso = self._to_iso(m.group(3), m.group(2), m.group(1))
            if iso:
                return iso

        # "15 May 2024" / "15 de maio de 2024" / "May 15, 2024"
        month_pat = "|".join(
            sorted({a for al in self._MONTH_ALIASES for a in al}, key=len, reverse=True)
        )
        m = re.search(
            rf"(\d{{1,2}})\s+(?:de\s+)?({month_pat})\.?,?\s+(?:de\s+)?(\d{{4}})",
            text,
            re.IGNORECASE,
        )
        if m:
            month = self._MONTHS.get(m.group(2).lower())
            if month:
                iso = self._to_iso(m.group(3), month, m.group(1))
                if iso:
                    return iso
        m = re.search(rf"({month_pat})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})", text, re.IGNORECASE)
        if m:
            month = self._MONTHS.get(m.group(1).lower())
            if month:
                iso = self._to_iso(m.group(3), month, m.group(2))
                if iso:
                    return iso

        # /2024/05/... (mês na URL, dia = 01)
        m = re.search(r"/(\d{4})/(\d{1,2})(?:/|$)", text)
        if m:
            iso = self._to_iso(m.group(1), m.group(2), 1)
            if iso:
                return iso

        return None

    @staticmethod
    def _to_iso(year: str | int, month: str | int, day: str | int) -> str | None:
        try:
            return date(int(year), int(month), int(day)).isoformat()
        except ValueError:
            return None

    def _is_candidate(self, text: str, url: str) -> bool:
        lower = f"{text} {url}".lower()
        if any(b in lower for b in self.BLACKLIST):
            return False
        if url.lower().endswith(".pdf") or "pdf" in url.lower():
            return True
        # HTML e demais: exige indício de documento (KEYWORDS) — links de
        # navegação do portal (menus, busca, social) não entram na fila
        has_keyword = any(k in lower for k in self.KEYWORDS)
        return bool(has_keyword and len(text) > 5)
