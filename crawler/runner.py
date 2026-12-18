"""Orchestrates the crawl: detect new items and enqueue downloads.

Links can be filtered by publication period BEFORE downloading/spending
LLM quota: items whose visible date falls outside ``date_from..date_to``
are discarded; items without any visible date are kept (the portal
doesn't show it — analysis can't discard what it can't see).
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

from core.browser import close_pool
from core.config import logger

from . import storage
from .downloader import download
from .spiders.base import Item
from .spiders.registry import get_spider


def filter_by_period(
    items: list[Item],
    date_from: date | None,
    date_to: date | None,
) -> tuple[list[Item], dict[str, int]]:
    """Split items by visible publication date.

    Returns ``(kept, stats)`` where stats has ``total``, ``kept``,
    ``discarded`` (out of period) and ``no_date`` (kept, date unknown).
    """
    if not date_from and not date_to:
        return items, {"total": len(items), "kept": len(items), "discarded": 0, "no_date": 0}

    kept: list[Item] = []
    discarded = 0
    no_date = 0

    for it in items:
        if not it.published_date:
            no_date += 1
            kept.append(it)
            continue
        try:
            d = date.fromisoformat(it.published_date)
        except ValueError:
            no_date += 1
            kept.append(it)
            continue
        if date_from and d < date_from:
            discarded += 1
            continue
        if date_to and d > date_to:
            discarded += 1
            continue
        kept.append(it)

    stats = {
        "total": len(items),
        "kept": len(kept),
        "discarded": discarded,
        "no_date": no_date,
    }
    return kept, stats


def _split_fetch_result(
    result: list[Item] | tuple[list[Item], dict[str, int]],
) -> tuple[list[Item], dict[str, int]]:
    """Normaliza o retorno de ``fetch_items``.

    ``HtmlListSpider`` devolve ``(items, stats)``; os demais spiders devolvem
    apenas ``items``. O runner aceita as duas formas para não quebrar a
    fonte (ex.: IMODOCS/login) quando o contrato diverge.
    """
    if isinstance(result, tuple):
        items, stats = result
        return list(items), dict(stats)
    items = list(result)
    return items, {
        "total_links": len(items),
        "discarded_blacklist": 0,
        "discarded_keywords": 0,
        "kept": len(items),
    }


def source_from_url(url: str, follow_depth: int = 1) -> dict[str, Any]:
    """Build an ad-hoc source config from a user-pasted URL.

    The source id is the domain, so dedup ("seen") and the "Fonte"
    filter work per analyzed domain. ``follow_depth=1`` segue os links de
    seção quando a página é um hub (sem documentos próprios).
    """
    from urllib.parse import urlparse

    domain = urlparse(url).netloc.lower().removeprefix("www.")
    return {
        "id": domain,
        "name": domain,
        "url": url,
        "type": "html_list",
        "follow_depth": max(0, int(follow_depth)),
    }


async def run_source(
    source: dict[str, Any],
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Run a single source and return (newly enqueued records, crawl stats).

    Stats combine link-gate discards (blacklist/keywords) with period
    discards and no-date counts so the UI can explain *why* 0 items
    resulted instead of just showing "nothing".
    """
    source_id = source.get("id", "")
    spider = get_spider(source)

    items, link_stats = _split_fetch_result(await spider.fetch_items())

    # Período ANTES do download/LLM: descarta o que está fora, mantém
    # links sem data visível
    items, period_stats = filter_by_period(items, date_from, date_to)
    if date_from or date_to:
        logger.info(
            "Período %s..%s: %d link(s) no período, %d fora, %d sem data (mantidos)",
            date_from or "*",
            date_to or "*",
            period_stats["kept"] - period_stats["no_date"],
            period_stats["discarded"],
            period_stats["no_date"],
        )

    stats = {
        "total_links": link_stats["total_links"],
        "discarded_blacklist": link_stats["discarded_blacklist"],
        "discarded_keywords": link_stats["discarded_keywords"],
        "discarded_period": period_stats["discarded"],
        "kept": period_stats["kept"],
        "no_date": period_stats["no_date"],
    }

    seen = storage.load_seen(source_id)
    new_records: list[dict[str, Any]] = []
    new_hashes: set[str] = set(seen)
    download_failed = 0

    for it in items:
        d = it.to_dict()
        d["source_name"] = source.get("name", "")
        h = storage.item_hash(d)
        if h in seen:
            continue
        try:
            content = await download(it.url)
        except Exception as exc:
            logger.warning("Download falhou %s: %s", it.url, exc)
            download_failed += 1
            continue
        record = storage.enqueue(d, content)
        if record:
            new_records.append(record)
            new_hashes.add(h)

    # Sem isto, "0 documentos" por falha de download parecia "sem novidades".
    stats["download_failed"] = download_failed
    storage.save_seen(source_id, new_hashes)
    return new_records, stats


async def _run_and_close(
    source: dict[str, Any],
    date_from: date | None,
    date_to: date | None,
) -> list[dict[str, Any]]:
    try:
        return await run_source(source, date_from, date_to)
    finally:
        await close_pool()


def run(
    url: str,
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Synchronous entry point: crawl one URL, optionally period-filtered.

    Returns ``(records, stats)``.
    """
    source = source_from_url(url)
    return asyncio.run(_run_and_close(source, date_from, date_to))


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Uso: python -m crawler.runner <url> [AAAA-MM-DD [AAAA-MM-DD]]")
        raise SystemExit(1)
    df = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else None
    dt = date.fromisoformat(sys.argv[3]) if len(sys.argv) > 3 else None
    records, _stats = run(sys.argv[1], df, dt)
    logger.info("Total de documentos novos: %d", len(records))
