r"""Coleta documentos do gabarito para avaliação (``data/eval``).

Baixa PDFs oficiais de fontes públicas e monta o manifesto
``arquivo;norma_esperada`` usado por ``scripts/eval_baseline.py``.
Resumível: documentos já baixados e validados são reaproveitados.

Fonte inicial: Document Library do Panama Ship Registry
(https://www.panamashipregistry.com/document-library-page/). Para normas
panamenhas (MMC/MMN) escolhe a versão do PDF mais próxima da data do
gabarito, valida que o PDF contém o código da norma e grava em
``data/eval/docs``.

Uso:
    .\.venv\Scripts\python.exe scripts/coletar_docs_eval.py [--apenas panama]
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openpyxl import load_workbook  # noqa: E402
from processor.spreadsheet_import import _import_sheet, _to_iso_date  # noqa: E402

BASELINE = ROOT / "data" / "baseline" / "Acompanhamento Normativo Completo.xlsx"
EVAL_DIR = ROOT / "data" / "eval"
PANAMA_LIBRARY_URL = "https://www.panamashipregistry.com/document-library-page/"
PANAMA_MEDIA_API = "https://www.panamashipregistry.com/wp-json/wp/v2/media"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

_MMC_RE = re.compile(r"\bmmc[-\s._]*0*(\d{1,3})\b", re.I)
_MMN_RE = re.compile(r"\bmmn[-\s._]*0*(\d{1,2})[-/\s._]*(\d{4})\b", re.I)


def _fold(text: Any) -> str:
    s = unicodedata.normalize("NFD", str(text or "").casefold())
    return "".join(c for c in s if not unicodedata.combining(c))


def _fetch_text(url: str, timeout: int = 40) -> str:
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _fetch_json(url: str, timeout: int = 40) -> Any:
    return json.loads(_fetch_text(url, timeout=timeout))


def load_normas(path: Path = BASELINE) -> list[dict[str, Any]]:
    """Normas únicas do Consolidado (primeira ocorrência = mais recente)."""
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        entries = _import_sheet("consolidado", wb["Consolidado"])
    finally:
        wb.close()
    seen: dict[str, dict[str, Any]] = {}
    for entry in entries:
        norma = (entry.get("norma") or "").strip()
        if not norma:
            continue
        key = re.sub(r"\s+", " ", norma).casefold()
        if key not in seen:
            seen[key] = entry
    return list(seen.values())


def _slug_code(norma: str) -> str:
    code = _norm_code(norma)
    if code is None:
        return ""
    kind, number, year = code
    if kind == "mmc":
        return f"mmc-{number}"
    return f"mmn-{number:02d}-{year}" if year else f"mmn-{number:02d}"


def parse_panama_library(html_text: str) -> list[dict[str, Any]]:
    """Extrai a tabela do Document Library (número, título, status, PDF)."""
    body = re.search(r"<tbody.*?</tbody>", html_text, re.S)
    if not body:
        return []
    docs: list[dict[str, Any]] = []
    for row in re.findall(r"<tr.*?</tr>", body.group(0), re.S):
        cells_raw = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        links = re.findall(r'href="([^"]+)"', row)

        def _clean(value: str) -> str:
            value = re.sub(r"<[^>]+>", " ", value)
            return re.sub(r"\s+", " ", html.unescape(value)).strip()

        cells = [_clean(c) for c in cells_raw]
        pdf = next((link for link in links if link.lower().endswith(".pdf")), "")
        docpage = next(
            (link for link in links if "/document/" in link and "/attachment/" not in link),
            "",
        )
        docs.append(
            {
                "number": cells[0] if cells else "",
                "title": cells[1] if len(cells) > 1 else "",
                "updated": cells[2] if len(cells) > 2 else "",
                "categories": cells[3] if len(cells) > 3 else "",
                "pdf": pdf,
                "docpage": docpage,
            }
        )
    return docs


def fetch_panama_library() -> list[dict[str, Any]]:
    return parse_panama_library(_fetch_text(PANAMA_LIBRARY_URL))


def search_panama_media(code_query: str) -> list[dict[str, Any]]:
    """Versões de um documento no acervo de mídia do site panamenho."""
    params = urllib.parse.urlencode(
        {
            "search": code_query,
            "per_page": "100",
            "_fields": "id,date,title,source_url",
        }
    )
    try:
        data = _fetch_json(f"{PANAMA_MEDIA_API}?{params}")
    except Exception:
        return []
    out = []
    for item in data if isinstance(data, list) else []:
        pdf = item.get("source_url") or ""
        if not pdf.lower().endswith(".pdf"):
            continue
        out.append(
            {
                "date": (item.get("date") or "")[:10],
                "title": ((item.get("title") or {}).get("rendered") or ""),
                "pdf": pdf,
                "docpage": "",
            }
        )
    return out


def _parse_date(value: Any) -> date | None:
    iso = _to_iso_date(value)
    if not iso:
        return None
    try:
        return date.fromisoformat(iso)
    except ValueError:
        return None


_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


def _parse_library_date(value: Any) -> date | None:
    """Converte ``November, 2026`` (mês/ano da biblioteca) em data."""
    m = re.search(r"([A-Za-z]+),?\s*(\d{4})", str(value or ""))
    if not m:
        return None
    month = _MONTHS.get(m.group(1).casefold())
    if not month:
        return None
    try:
        return date(int(m.group(2)), month, 1)
    except ValueError:
        return None


_MMC_FIND = re.compile(r"\bmmc(?:mmc)?\b\D{0,6}0*(\d{1,3})(?!\d)")
_MMN_FIND = re.compile(r"\b(?:mmn|mn)\b\D{0,6}0*(\d{1,3})(?:[-/\s._]*(\d{4}))?\b")


def _norm_code(norma: str) -> tuple[str, int, str] | None:
    """Código (tipo, número, ano) de uma norma panamenha (MMC/MMN/MN)."""
    folded = _fold(norma)
    mmc = _MMC_FIND.search(folded)
    if mmc:
        return ("mmc", int(mmc.group(1)), "")
    mmn = _MMN_FIND.search(folded)
    if mmn:
        return ("mmn", int(mmn.group(1)), mmn.group(2) or "")
    mcm = re.search(r"\bmcm\b\D{0,6}0*(\d{1,3})(?!\d)", folded)
    if mcm:  # grafia "MCM-359" no gabarito para Merchant Marine Circular
        return ("mmc", int(mcm.group(1)), "")
    return None


def _code_matches(target: tuple[str, int, str], codes: set[tuple[str, int, str]]) -> bool:
    kind, number, year = target
    for cand_kind, cand_number, cand_year in codes:
        if cand_kind != kind or cand_number != number:
            continue
        if not year or not cand_year or cand_year == year:
            return True
    return False


def _candidate_codes(candidate: dict[str, Any]) -> set[tuple[str, int, str]]:
    """Códigos extraídos sem confundir MMC-30 com MMC-307."""
    codes: set[tuple[str, int, str]] = set()
    number = str(candidate.get("number", "")).strip()
    if number.isdigit():
        codes.add(("mmc", int(number), ""))
    hay = _fold(
        " ".join(
            [
                number,
                candidate.get("title", ""),
                candidate.get("pdf", ""),
            ]
        )
    )
    for match in re.finditer(r"\bmmc\b\D{0,6}0*(\d{1,3})(?!\d)", hay):
        codes.add(("mmc", int(match.group(1)), ""))
    for match in re.finditer(r"\bmmn\b\D{0,6}0*(\d{1,2})[-/\s._]*(\d{4})\b", hay):
        codes.add(("mmn", int(match.group(1)), match.group(2)))
    return codes


def _title_similarity(norma: str, candidate: dict[str, Any]) -> float:
    words = {
        w
        for w in re.findall(r"[a-z0-9]{3,}", _fold(norma))
        if w not in {"the", "and", "for", "with", "circular", "merchant", "marine"}
    }
    hay = _fold(" ".join([candidate.get("title", ""), candidate.get("number", "")]))
    if not words:
        return 0.0
    return sum(1 for w in words if w in hay) / len(words)


def _is_cancelled(candidate: dict[str, Any]) -> bool:
    text = _fold(" ".join([candidate.get("title", ""), candidate.get("pdf", "")]))
    return "cancel" in text


def _is_annex(candidate: dict[str, Any]) -> bool:
    text = _fold(" ".join([candidate.get("title", ""), candidate.get("pdf", "")]))
    return any(
        word in text
        for word in ("annex", "anexo", "exhibit", "hipervinculo", "hyperlink", "attachment")
    )


def _legacy_mmc_code(norma: str) -> int | None:
    """Código antigo citado como ``MM375`` (sem o ``C``) no gabarito."""
    m = re.search(r"\bmm(?!c|n)\s?-?\s?0*(\d{1,3})(?!\d)", _fold(norma))
    return int(m.group(1)) if m else None


def choose_panama_candidate(
    norma: str,
    baseline_date: date | None,
    library: list[dict[str, Any]],
    media_cache: dict[str, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    """Escolhe o PDF mais coerente com a norma e a data do gabarito."""
    target_code = _norm_code(norma)
    if target_code is None:
        return None

    def _gather(code: tuple[str, int, str]) -> list[dict[str, Any]]:
        kind, number, year = code
        if kind == "mmc":
            query = f"MMC-{number}"
        else:
            query = f"MMN-{number:02d}-{year}" if year else f"MMN-{number:02d}"
        if query not in media_cache:
            media_cache[query] = search_panama_media(query)
        items: list[dict[str, Any]] = []
        for doc in library:
            if not doc.get("pdf"):
                continue
            item = dict(doc)
            item["date"] = _parse_library_date(doc.get("updated"))
            items.append(item)
        items.extend(dict(v) for v in media_cache[query])
        return [c for c in items if _code_matches(code, _candidate_codes(c))]

    candidates = _gather(target_code)
    if not candidates:
        legacy = _legacy_mmc_code(norma)
        if legacy is not None and target_code != ("mmc", legacy, ""):
            target_code = ("mmc", legacy, "")
            candidates = _gather(target_code)
    if not candidates:
        return None
    active = [c for c in candidates if not _is_cancelled(c)]
    if active:
        candidates = active
    folded_norma = _fold(norma)
    if not any(w in folded_norma for w in ("annex", "anexo", "exhibit")):
        main = [c for c in candidates if not _is_annex(c)]
        if main:
            candidates = main

    target = (baseline_date + timedelta(days=15)) if baseline_date else date.today()

    def _sort_key(item: dict[str, Any]) -> tuple[float, float]:
        item_date = item.get("date")
        if isinstance(item_date, str):
            item_date = _parse_date(item_date)
        if item_date is None:
            distance = 1_000_000.0
        elif baseline_date is not None:
            distance = float(abs((item_date - target).days))
        else:
            # Sem data no gabarito: prefere a versão mais recente.
            distance = float((date(2100, 1, 1) - item_date).days)
        return (distance, -_title_similarity(norma, item))

    candidates.sort(key=_sort_key)
    chosen = dict(candidates[0])
    kind, number, _year = target_code
    chosen["_validate_norma"] = f"MMC-{number}" if kind == "mmc" else f"MMN-{number}"
    return chosen


def validate_pdf_contains_code(path: Path, norma: str) -> bool:
    """Confere no texto do PDF se o código da norma aparece no documento.

    PDFs digitalizados (sem camada de texto) são aceitos pela correspondência
    do código no título/URL feita antes do download.
    """
    try:
        import fitz
    except Exception:
        return True
    try:
        doc = fitz.open(path)
        text = " ".join(doc.load_page(i).get_text("text") for i in range(min(4, len(doc))))
        doc.close()
    except Exception:
        return False
    if len(text.strip()) < 60:
        return True
    folded = _fold(text)
    code = _norm_code(norma)
    if code is None:
        return True
    kind, number, year = code
    if kind == "mmc":
        return bool(
            re.search(
                rf"\b(?:mmc|merchant\s+marine\s+circular|circular)\b\D{{0,10}}0*{number}(?!\d)",
                folded,
            )
        )
    if year:
        return bool(re.search(rf"\b(?:mmn|mn)\b\D{{0,8}}0*{number}\D{{0,6}}{year}\b", folded))
    return bool(re.search(rf"\b(?:mmn|mn)\b\D{{0,8}}0*{number}(?!\d)", folded))


async def _download_one(url: str, dest: Path, sem: asyncio.Semaphore) -> None:
    from crawler.downloader import download

    async with sem:
        data = await download(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


async def download_many(
    jobs: list[tuple[int, str, dict[str, Any], Path]],
    status: dict[str, Any],
    concurrency: int = 4,
) -> int:
    """Baixa PDFs em paralelo; devolve quantos foram baixados/validados."""
    sem = asyncio.Semaphore(concurrency)
    ok = 0

    async def _run(job):
        idx, norma, candidate, dest = job
        key = str(idx)
        url = candidate["pdf"]
        try:
            rel = str(dest.relative_to(dest.parent.parent)).replace("\\", "/")
        except ValueError:
            rel = dest.name
        info = {
            "norma": norma,
            "url": url,
            "arquivo": rel,
        }
        try:
            await _download_one(url, dest, sem)
            if not validate_pdf_contains_code(dest, norma):
                dest.unlink(missing_ok=True)
                info["status"] = "pdf_sem_codigo"
                status[key] = info
                return 0
            info["status"] = "baixado"
            status[key] = info
            return 1
        except Exception as exc:
            info["status"] = "erro"
            info["erro"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            status[key] = info
            dest.unlink(missing_ok=True)
            return 0

    results = await asyncio.gather(*(_run(job) for job in jobs))
    ok = sum(results)
    return ok


def _safe_filename(index: int, norma: str, code: str) -> str:
    base = code or re.sub(r"[^a-z0-9]+", "-", _fold(norma))[:50].strip("-")
    return f"{index:03d}_{base or 'norma'}.pdf"


def _clean_norma(norma: str) -> str:
    return re.sub(r"\s+", " ", norma).strip()


def _manifest_add(manifest: dict[str, str], norma: str, arquivo: str) -> None:
    manifest.setdefault(_clean_norma(norma), arquivo)


def write_manifest(manifest: dict[str, str], path: Path) -> None:
    """Grava ``arquivo;norma_esperada`` em ordem estável de arquivo."""
    linhas: dict[str, str] = {}
    for nome, arquivo in manifest.items():
        chave = _clean_norma(nome)
        if chave:
            linhas.setdefault(chave, arquivo)
    lines = ["arquivo;norma_esperada"]
    for nome, arquivo in sorted(linhas.items(), key=lambda kv: (kv[1], kv[0])):
        lines.append(f"{arquivo};{nome}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_manifest_map(path: Path) -> dict[str, str]:
    manifest: dict[str, str] = {}
    if not path.exists():
        return manifest
    for line in path.read_text(encoding="utf-8").splitlines():
        if ";" not in line:
            continue
        arquivo, norma = line.split(";", 1)
        norma = re.sub(r"\s+", " ", norma).strip()
        if arquivo and norma and arquivo != "arquivo":
            manifest[norma] = arquivo
    return manifest


def collect_panama(
    normas: list[dict[str, Any]],
    eval_dir: Path,
    status: dict[str, Any],
    manifest: dict[str, str],
) -> int:
    library = fetch_panama_library()
    media_cache: dict[str, list[dict[str, Any]]] = {}
    docs_dir = eval_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)

    jobs: list[tuple[int, str, dict[str, Any], Path]] = []
    for idx, entry in enumerate(normas, start=1):
        norma = entry["norma"]
        texto_busca = norma
        if _norm_code(norma) is None:
            requisito = str(entry.get("requisito") or "")
            if _norm_code(requisito) is not None:
                texto_busca = f"{requisito} {norma}"
        code = _slug_code(texto_busca)
        if not code:
            continue
        key = str(idx)
        dest = docs_dir / _safe_filename(idx, norma, code)
        rel = str(dest.relative_to(eval_dir)).replace("\\", "/")
        if key in status and status[key].get("status") == "baixado" and dest.exists():
            chave = status[key].get("norma_chave") or texto_busca
            if validate_pdf_contains_code(dest, chave):
                _manifest_add(manifest, norma, rel)
                continue
        baseline_date = _parse_date(entry.get("data_publicacao"))
        candidate = choose_panama_candidate(texto_busca, baseline_date, library, media_cache)
        if candidate is None:
            status[key] = {"norma": norma, "status": "sem_candidato"}
            continue
        jobs.append((idx, norma, candidate, dest, texto_busca))
        time.sleep(0.02)

    async def _run_jobs() -> int:
        ok_count = 0
        sem = asyncio.Semaphore(4)

        async def _run(job):
            nonlocal ok_count
            j_idx, j_norma, cand, j_dest, j_texto = job
            j_key = str(j_idx)
            url = cand["pdf"]
            j_rel = str(j_dest.relative_to(eval_dir)).replace("\\", "/")
            chave = cand.get("_validate_norma") or j_texto
            info = {"norma": j_norma, "url": url, "arquivo": j_rel, "norma_chave": chave}
            try:
                await _download_one(url, j_dest, sem)
                if not validate_pdf_contains_code(j_dest, chave):
                    j_dest.unlink(missing_ok=True)
                    info["status"] = "pdf_sem_codigo"
                    status[j_key] = info
                    return
                info["status"] = "baixado"
                status[j_key] = info
                _manifest_add(manifest, j_norma, j_rel)
                ok_count += 1
            except Exception as exc:
                info["status"] = "erro"
                info["erro"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                status[j_key] = info
                j_dest.unlink(missing_ok=True)

        await asyncio.gather(*(_run(job) for job in jobs))
        return ok_count

    return asyncio.run(_run_jobs())


NR_INDEX_URL = (
    "https://www.gov.br/trabalho-e-emprego/pt-br/acesso-a-informacao/"
    "participacao-social/conselhos-e-orgaos-colegiados/"
    "comissao-tripartite-partitaria-permanente/normas-regulamentadora/"
    "normas-regulamentadoras-vigentes"
)


def _nr_number(norma: str) -> int | None:
    """Número da NR quando a norma do gabarito é a própria NR (ex.: NR 06)."""
    m = re.match(r"^\s*nr\s*[-–]?\s*0*(\d{1,2})\b", _fold(norma))  # noqa: RUF001
    return int(m.group(1)) if m else None


def _choose_nr_pdf(page_html: str, nr: int) -> str | None:
    pdfs = sorted(
        {
            html.unescape(url)
            for url in re.findall(r'https?://[^"\']+?\.pdf(?:\?[^"\']*)?', page_html)
        }
    )
    bad = (
        "manual",
        "cartilha",
        "faq",
        "portaria",
        "relatorio",
        "guia",
        "perguntas",
        "avaliacao",
        "modelo",
        "checklist",
        "quadro",
        "revogad",
    )
    best: tuple[tuple[int, int, int, int], str] | None = None
    for url in pdfs:
        filename = _fold(urllib.parse.unquote(url.rsplit("/", 1)[-1]))
        if not re.match(rf"^nr-?0*{nr}(?!\d)", filename):
            continue
        if any(word in filename for word in bad):
            continue
        years = [int(y) for y in re.findall(r"20\d{2}", filename)]
        score = (
            1 if "atualizada" in filename else 0,
            max(years) if years else 0,
            1 if "/normas-regulamentadoras/" in _fold(url) else 0,
            1 if len(filename) < 30 else 0,
        )
        if best is None or score > best[0]:
            best = (score, url)
    return best[1] if best else None


def _validate_nr_pdf(path: Path, nr: int) -> bool:
    try:
        import fitz
    except Exception:
        return True
    try:
        doc = fitz.open(path)
        text = " ".join(doc.load_page(i).get_text("text") for i in range(min(4, len(doc))))
        doc.close()
    except Exception:
        return False
    if len(text.strip()) < 60:
        return True
    folded = _fold(text)
    return bool(
        re.search(rf"\bnr\s*[-–]?\s*0*{nr}(?!\d)", folded)  # noqa: RUF001
        or ("norma regulamentadora" in folded and re.search(rf"\b0*{nr}\b", folded))
    )


def collect_brasil_nr(
    normas: list[dict[str, Any]],
    eval_dir: Path,
    status: dict[str, Any],
    manifest: dict[str, str],
) -> int:
    """Baixa as NRs vigentes no portal do Ministério do Trabalho (gov.br)."""
    targets: dict[int, list[str]] = {}
    for entry in normas:
        nr = _nr_number(entry["norma"])
        if nr is not None:
            targets.setdefault(nr, []).append(entry["norma"])
    if not targets:
        return 0
    index_html = _fetch_text(NR_INDEX_URL)
    links: dict[int, str] = {}
    for href, label in re.findall(r'href="([^"]+)"[^>]*>(.*?)</a>', index_html, re.S):
        text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", label))).strip()
        m = re.match(r"NR-(\d+)\b", text)
        if m:
            links[int(m.group(1))] = html.unescape(href)

    docs_dir = eval_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    for nr, nomes in sorted(targets.items()):
        key = f"nr-{nr:02d}"
        dest = docs_dir / f"br-nr-{nr:02d}.pdf"
        rel = str(dest.relative_to(eval_dir)).replace("\\", "/")
        if not (
            status.get(key, {}).get("status") == "baixado"
            and dest.exists()
            and _validate_nr_pdf(dest, nr)
        ):
            page_url = links.get(nr)
            if not page_url:
                status[key] = {"norma": nomes[0], "status": "sem_pagina"}
                continue
            try:
                page_html = _fetch_text(page_url)
                pdf_url = _choose_nr_pdf(page_html, nr)
            except Exception as exc:
                status[key] = {
                    "norma": nomes[0],
                    "status": "erro",
                    "erro": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
                continue
            if not pdf_url:
                status[key] = {"norma": nomes[0], "status": "sem_pdf"}
                continue
            info = {"norma": nomes[0], "url": pdf_url, "arquivo": rel}
            try:
                asyncio.run(download_many([(0, nomes[0], {"pdf": pdf_url}, dest)], {str(0): {}}))
                if not dest.exists() or not _validate_nr_pdf(dest, nr):
                    dest.unlink(missing_ok=True)
                    info["status"] = "pdf_sem_codigo"
                    status[key] = info
                    continue
            except Exception as exc:
                dest.unlink(missing_ok=True)
                info["status"] = "erro"
                info["erro"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                status[key] = info
                continue
            info["status"] = "baixado"
            status[key] = info
            downloaded += 1
        for nome in nomes:
            manifest.setdefault(nome, rel)
    return downloaded


IACS_API = "https://iacs.flumeserver.co.za/wp-json/wp/v2"


def _iacs_number(norma: str) -> int | None:
    m = re.search(r"\brec(?:omendacao|ommendation)?[\s.]*0*(\d{1,3})(?!\d)", _fold(norma))
    return int(m.group(1)) if m else None


def _is_iacs_norm(entry: dict[str, Any]) -> bool:
    req = _fold(entry.get("requisito", ""))
    return (
        req == "iacs" or req.startswith("iacs") or _iacs_number(entry.get("norma", "")) is not None
    )


def _iacs_is_current(acf: dict[str, Any]) -> bool:
    for key in ("is_current_cl_1", "is_current_ul_1", "is_current_cl_2", "is_current_ul_2"):
        value = acf.get(key)
        if value in (["yes"], "yes", True, [True]):
            return True
    return False


def _choose_iacs_publication(items: list[dict[str, Any]], rec: int) -> dict[str, Any] | None:
    pat = re.compile(rf"\brec\b[\s._-]*0*{rec}(?!\d)")
    valid: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        acf = item.get("acf") or {}
        hay = _fold(
            " ".join(
                [
                    str(item.get("slug") or ""),
                    str((item.get("title") or {}).get("rendered") or ""),
                    str(acf.get("publication_name") or ""),
                ]
            )
        )
        if not pat.search(hay.replace("-", " ")):
            continue
        if "deleted" in hay or "withdrawn" in hay:
            continue
        file_id = acf.get("file")
        if not isinstance(file_id, int) or file_id <= 0:
            continue
        valid.append(item)
    if not valid:
        return None
    valid.sort(
        key=lambda it: (
            1 if _iacs_is_current(it.get("acf") or {}) else 0,
            str(it.get("modified") or it.get("date") or ""),
        ),
        reverse=True,
    )
    return valid[0]


def _validate_iacs_pdf(path: Path, rec: int) -> bool:
    try:
        import fitz
    except Exception:
        return True
    try:
        doc = fitz.open(path)
        text = " ".join(doc.load_page(i).get_text("text") for i in range(min(4, len(doc))))
        doc.close()
    except Exception:
        return False
    if len(text.strip()) < 60:
        return True
    folded = _fold(text)
    return bool(
        re.search(rf"\brec(?:ommendation)?\b\D{{0,8}}0*{rec}(?!\d)", folded)
        or re.search(rf"\bno\.?\s*0*{rec}(?!\d)", folded)
    )


def _iacs_title_words(norma: str) -> list[str]:
    stop = {
        "rec",
        "rev",
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "other",
        "recommended",
        "recommendation",
    }
    words = [w for w in re.findall(r"[a-z]{4,}", _fold(norma)) if w not in stop]
    return list(dict.fromkeys(words))


def _iacs_fallback_by_title(norma: str) -> dict[str, Any] | None:
    """Quando o número do gabarito não existe, procura pelo título."""
    words = _iacs_title_words(norma)
    if not words:
        return None
    query = " ".join(words[:6])
    params = urllib.parse.urlencode(
        {
            "search": query,
            "per_page": "30",
            "_fields": "id,slug,title,modified,acf",
        }
    )
    items = _fetch_json(f"{IACS_API}/publications?{params}")
    best: tuple[float, dict[str, Any]] | None = None
    for item in items if isinstance(items, list) else []:
        acf = item.get("acf") or {}
        file_id = acf.get("file")
        if not isinstance(file_id, int) or file_id <= 0:
            continue
        hay = _fold(
            " ".join(
                [
                    str(acf.get("publication_name") or ""),
                    str(acf.get("publication_description") or ""),
                    str((item.get("title") or {}).get("rendered") or ""),
                ]
            )
        )
        if (
            "deleted" in str(item.get("slug") or "")
            and "rec" in hay
            and "deleted" in _fold(str((item.get("title") or {}).get("rendered") or ""))
        ):
            # Publicação marcada como deletada não representa a norma vigente.
            continue
        hits = sum(1 for w in words if w in hay)
        score = hits / len(words)
        if score >= 0.5 and (best is None or score > best[0]):
            best = (score, item)
    return best[1] if best else None


def _iacs_publication_rec(item: dict[str, Any]) -> int | None:
    acf = item.get("acf") or {}
    text = _fold(
        " ".join(
            [
                str(acf.get("publication_name") or ""),
                str((item.get("title") or {}).get("rendered") or ""),
            ]
        )
    )
    m = re.search(r"\brec\b[\s._-]*0*(\d{1,3})(?!\d)", text)
    return int(m.group(1)) if m else None


def collect_iacs(
    normas: list[dict[str, Any]],
    eval_dir: Path,
    status: dict[str, Any],
    manifest: dict[str, str],
) -> int:
    """Baixa recomendações IACS via API pública de publicações do site."""
    targets: dict[int, list[str]] = {}
    for entry in normas:
        if not _is_iacs_norm(entry):
            continue
        rec = _iacs_number(entry["norma"])
        if rec is None:
            status[f"iacs-sem-codigo-{len(status) + 1}"] = {
                "norma": entry["norma"],
                "status": "sem_codigo",
            }
            continue
        targets.setdefault(rec, []).append(entry["norma"])
    if not targets:
        return 0
    docs_dir = eval_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    for rec, nomes in sorted(targets.items()):
        key = f"iacs-rec-{rec:03d}"
        dest = docs_dir / f"iacs-rec-{rec:03d}.pdf"
        rel = str(dest.relative_to(eval_dir)).replace("\\", "/")
        existing_info = status.get(key, {})
        existing_rec = int(existing_info.get("rec_documento") or rec)
        if not (
            existing_info.get("status") == "baixado"
            and dest.exists()
            and _validate_iacs_pdf(dest, existing_rec)
        ):
            try:
                params = urllib.parse.urlencode(
                    {
                        "search": f"Rec {rec}",
                        "per_page": "50",
                        "_fields": "id,slug,title,modified,acf",
                    }
                )
                items = _fetch_json(f"{IACS_API}/publications?{params}")
            except Exception as exc:
                status[key] = {
                    "norma": nomes[0],
                    "status": "erro",
                    "erro": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
                continue
            chosen = _choose_iacs_publication(items, rec)
            nota = ""
            if chosen is None:
                try:
                    chosen = _iacs_fallback_by_title(nomes[0])
                except Exception:
                    chosen = None
                if chosen is not None:
                    actual_rec = _iacs_publication_rec(chosen)
                    if actual_rec and actual_rec != rec:
                        nota = (
                            f"gabarito indica Rec {rec}, mas o documento com o "
                            f"título correspondente é Rec {actual_rec}"
                        )
            if chosen is None:
                status[key] = {"norma": nomes[0], "status": "sem_publicacao"}
                continue
            actual_rec = _iacs_publication_rec(chosen) or rec
            file_id = (chosen.get("acf") or {}).get("file")
            try:
                media = _fetch_json(f"{IACS_API}/media/{file_id}?_fields=id,source_url,title")
                url = media.get("source_url") or ""
            except Exception as exc:
                status[key] = {
                    "norma": nomes[0],
                    "status": "erro",
                    "erro": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
                continue
            if not url.lower().endswith(".pdf"):
                status[key] = {"norma": nomes[0], "status": "sem_pdf"}
                continue
            info = {
                "norma": nomes[0],
                "url": url,
                "arquivo": rel,
                "rec_documento": actual_rec,
            }
            if nota:
                info["observacao"] = nota
            try:
                asyncio.run(download_many([(0, nomes[0], {"pdf": url}, dest)], {str(0): {}}))
                if not dest.exists() or not _validate_iacs_pdf(dest, actual_rec):
                    dest.unlink(missing_ok=True)
                    info["status"] = "pdf_sem_codigo"
                    status[key] = info
                    continue
            except Exception as exc:
                dest.unlink(missing_ok=True)
                info["status"] = "erro"
                info["erro"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                status[key] = info
                continue
            info["status"] = "baixado"
            status[key] = info
            downloaded += 1
        for nome in nomes:
            _manifest_add(manifest, nome, rel)
    return downloaded


LR_CLASS_NEWS_URL = "https://www.lr.org/en/knowledge/class-news/"


def _lr_class_news(norma: str) -> tuple[int, int] | None:
    m = re.search(r"class\s*news\s*0*(\d{1,2})\s*/\s*(20\d{2})", _fold(norma))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _lr_target(entry: dict[str, Any]) -> tuple[int, int] | None:
    code = _lr_class_news(entry["norma"])
    if code is not None:
        return code
    requisito = str(entry.get("requisito") or "")
    code = _lr_class_news(requisito)
    if code is not None:
        return code
    if any(k in _fold(requisito) for k in ("lloyd", "lr", "class news")):
        m = re.match(r"\s*0*(\d{1,2})/(\d{2})\b", _fold(entry["norma"]))
        if m:
            return int(m.group(1)), 2000 + int(m.group(2))
    return None


def _choose_lr_pdf(page_html: str, urls: list[str]) -> str | None:
    if not urls:
        return None
    main = [
        u
        for u in urls
        if "class_news" in u.rsplit("/", 1)[-1].casefold()
        or "class-news" in u.rsplit("/", 1)[-1].casefold()
    ]
    if main:
        return main[0]
    page_text = _fold(
        html.unescape(
            re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", page_html, flags=re.S)
        )
    )
    best: tuple[tuple[int, int], str] | None = None
    for url in urls:
        filename = _fold(urllib.parse.unquote(url.rsplit("/", 1)[-1]))
        tokens = [
            t
            for t in re.findall(r"\d{3,4}", filename)
            if t not in {"2020", "2021", "2022", "2023", "2024", "2025", "2026"}
        ]
        positions = [page_text.find(t) for t in tokens if page_text.find(t) >= 0]
        pos = min(positions) if positions else 10**9
        score = (pos, len(url))
        if best is None or score < best[0]:
            best = (score, url)
    return best[1] if best else urls[0]


def _resolve_lr_pdf_url(url: str) -> str:
    """Resolve o wrapper HTML do Pardot que aponta para o PDF no storage."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=45) as resp:
        body = resp.read(4096)
        if body.startswith(b"%PDF-"):
            return url
    text = body.decode("utf-8", "replace")
    m = re.search(r"https://storage\.pardot\.com/[^\"'\s>]+\.pdf", text)
    if m:
        return html.unescape(m.group(0))
    return url


def _validate_pdf_magic(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def collect_lr(
    normas: list[dict[str, Any]],
    eval_dir: Path,
    status: dict[str, Any],
    manifest: dict[str, str],
) -> int:
    """Baixa Class News da Lloyd's Register (páginas públicas do lr.org)."""
    targets: dict[tuple[int, int], list[str]] = {}
    for entry in normas:
        code = _lr_target(entry)
        if code is not None:
            targets.setdefault(code, []).append(entry["norma"])
    if not targets:
        return 0
    docs_dir = eval_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    for (num, year), nomes in sorted(targets.items()):
        key = f"lr-cn-{num:02d}-{year % 100:02d}"
        dest = docs_dir / f"lr-class-news-{num:02d}-{year % 100:02d}.pdf"
        rel = str(dest.relative_to(eval_dir)).replace("\\", "/")
        if not (
            status.get(key, {}).get("status") == "baixado"
            and dest.exists()
            and _validate_pdf_magic(dest)
        ):
            url_page = f"{LR_CLASS_NEWS_URL}{num:02d}-{year % 100:02d}/"
            try:
                page = _fetch_text(url_page)
            except Exception as exc:
                status[key] = {
                    "norma": nomes[0],
                    "status": "erro",
                    "erro": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
                continue
            anchors = re.findall(
                r'<a[^>]+href="([^"]+\.pdf[^"]*)"[^>]*>(.*?)</a>',
                page,
                re.S | re.I,
            )
            urls = list(dict.fromkeys(html.unescape(u) for u, _label in anchors))
            pdf_url = _choose_lr_pdf(page, urls)
            if not pdf_url:
                status[key] = {
                    "norma": nomes[0],
                    "status": "sem_pdf",
                    "pagina": url_page,
                }
                continue
            try:
                pdf_url = _resolve_lr_pdf_url(pdf_url)
            except Exception as exc:
                status[key] = {
                    "norma": nomes[0],
                    "url": pdf_url,
                    "status": "erro",
                    "erro": f"{type(exc).__name__}: {str(exc)[:200]}",
                    "pagina": url_page,
                }
                continue
            info = {"norma": nomes[0], "url": pdf_url, "arquivo": rel, "pagina": url_page}
            if (
                "class_news" not in pdf_url.rsplit("/", 1)[-1].casefold()
                and "class-news" not in pdf_url.rsplit("/", 1)[-1].casefold()
            ):
                info["observacao"] = (
                    "PDF anexo da Class News (a página não oferece PDF próprio da Class News)"
                )
            try:
                asyncio.run(download_many([(0, nomes[0], {"pdf": pdf_url}, dest)], {str(0): {}}))
                if not dest.exists() or not _validate_pdf_magic(dest):
                    dest.unlink(missing_ok=True)
                    info["status"] = "arquivo_invalido"
                    status[key] = info
                    continue
            except Exception as exc:
                dest.unlink(missing_ok=True)
                info["status"] = "erro"
                info["erro"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                status[key] = info
                continue
            info["status"] = "baixado"
            status[key] = info
            downloaded += 1
        for nome in nomes:
            _manifest_add(manifest, nome, rel)
    return downloaded


IMO_MEDIA_HOSTS = (
    "https://www.panamashipregistry.com",
    "https://www.bahamasmaritime.com",
)
IMO_MEDIA_QUERIES = ("MEPC", "MSC", "Circ", "Resolution", "BWM", "STCW", "FAL", "Circular Letter")

_IMO_CIRC_RE = re.compile(
    r"\b(?P<prefix>msc|mepc|sn|bwm|stcw|fal|imo|a|iii|sse|sdc|ppr|ccc|nscr|htw|leg)"
    r"(?:\s*[-.]\s*(?P<prefix2>msc|mepc))?"
    r"(?:\s*[./-]?\s*(?P<sub>\d{1,2}|i{1,3}))?"
    r"[\s./-]*circ(?:ular)?[\s./-]*"
    r"(?P<number>\d{1,4})"
    r"(?:\s*\((?P<session>\d{1,3})\))?"
    r"(?:[\s./-]*rev[.\s_-]*(?P<rev>\d+))?"
    r"(?:[\s./-]*add[.\s_-]*(?P<add>\d+))?",
    re.I,
)
_IMO_RES_RE = re.compile(
    r"\b(?P<prefix>msc|mepc|a|iii|sse|sdc|ppr|ccc|nscr|htw|leg|fal|stcw|bwm|sn|imo)"
    r"[\s.]*(?P<number>\d{1,4})\s*\((?P<session>\d{1,3})\)"
    r"(?:[\s./-]*rev[.\s_-]*(?P<rev>\d+))?",
    re.I,
)
_IMO_CL_RE = re.compile(
    r"(?:circular[\s_-]+letter|carta[\s_-]+circular|circular)[\s_-]*"
    r"(?:n(?:o|º|°|\?)?[.\s_-]*)?"
    r"(?P<number>\d{3,4})(?:[\s./-]*add[.\s_-]*(?P<add>\d+))?"
    r"(?:[\s./-]*rev[.\s_-]*(?P<rev>\d+))?",
    re.I,
)


def _canon_imo_prefix(prefix: str) -> str:
    p = _fold(prefix).replace(" ", "")
    p = re.sub(r"[.-]i(?=\d|$)", ".1", p)
    p = re.sub(r"[.-]i$", ".1", p)
    p = re.sub(r"[^a-z0-9]", "", p)
    # MSC1/MSC.I -> msc1; MSC-MEPC.2 -> mscmepc2
    p = re.sub(r"^msc(\d)$", r"msc\1", p)
    return p


def _imo_matches(text: str) -> list[tuple[int, tuple[str, int, str, str, str]]]:
    """Códigos IMO com posição: (prefixo, número, revisão, adendo, sessão)."""
    folded = _fold(text)
    out: list[tuple[int, tuple[str, int, str, str, str]]] = []
    for m in _IMO_CIRC_RE.finditer(folded):
        prefix = m.group("prefix")
        if m.group("prefix2"):
            prefix += "-" + m.group("prefix2")
        if m.group("sub"):
            prefix += "." + m.group("sub")
        out.append(
            (
                m.start(),
                (
                    _canon_imo_prefix(prefix),
                    int(m.group("number")),
                    m.group("rev") or "",
                    m.group("add") or "",
                    m.group("session") or "",
                ),
            )
        )
    for m in _IMO_RES_RE.finditer(folded):
        out.append(
            (
                m.start(),
                (
                    _canon_imo_prefix(m.group("prefix")),
                    int(m.group("number")),
                    m.group("rev") or "",
                    "",
                    m.group("session") or "",
                ),
            )
        )
    for m in _IMO_CL_RE.finditer(folded):
        out.append(
            (
                m.start(),
                (
                    "cl",
                    int(m.group("number")),
                    m.group("rev") or "",
                    m.group("add") or "",
                    "",
                ),
            )
        )
    out.sort(key=lambda pair: pair[0])
    return out


def _imo_codes(text: str) -> set[tuple[str, int, str, str, str]]:
    return {code for _pos, code in _imo_matches(text)}


def _imo_target(norma: str, max_pos: int = 90) -> tuple[str, int, str, str, str] | None:
    matches = _imo_matches(norma)
    if not matches or matches[0][0] > max_pos:
        return None
    return matches[0][1]


def _imo_code_label(code: tuple[str, int, str, str, str]) -> str:
    prefix, number, rev, add, session = code
    label = f"{prefix}-{number}"
    if session:
        label += f"-{session}"
    if rev:
        label += f"-rev{rev}"
    if add:
        label += f"-add{add}"
    return label


def fetch_imo_media_index(eval_dir: Path) -> list[dict[str, Any]]:
    """Índice de PDFs IMO nos acervos WordPress públicos (cache local)."""
    cache = eval_dir / "_imo_media_index.json"
    if cache.exists():
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            pass
    items: dict[str, dict[str, Any]] = {}
    for host in IMO_MEDIA_HOSTS:
        for query in IMO_MEDIA_QUERIES:
            page = 1
            while page <= 6:
                params = urllib.parse.urlencode(
                    {
                        "search": query,
                        "per_page": "100",
                        "page": str(page),
                        "_fields": "id,date,title,source_url",
                    }
                )
                url = f"{host}/wp-json/wp/v2/media?{params}"
                try:
                    data = _fetch_json(url, timeout=45)
                except Exception:
                    break
                if not isinstance(data, list) or not data:
                    break
                for item in data:
                    pdf = item.get("source_url") or ""
                    if not pdf.lower().endswith(".pdf"):
                        continue
                    title = html.unescape(
                        re.sub(r"<[^>]+>", " ", (item.get("title") or {}).get("rendered") or "")
                    )
                    items[pdf] = {
                        "host": host,
                        "date": (item.get("date") or "")[:10],
                        "title": re.sub(r"\s+", " ", title).strip(),
                        "pdf": pdf,
                    }
                if len(data) < 100:
                    break
                page += 1
            time.sleep(0.1)
    result = list(items.values())
    cache.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result


def _imo_candidate_score(
    target: tuple[str, int, str, str, str],
    cand_codes: set[tuple[str, int, str, str, str]],
) -> tuple[int, int, int] | None:
    """Menor é melhor; None quando o candidato não tem o código alvo."""
    best: tuple[int, int, int] | None = None
    t_prefix, t_num, t_rev, t_add, t_session = target
    for prefix, num, rev, add, session in cand_codes:
        if prefix != t_prefix or num != t_num:
            continue
        # Revisão/adendo explícitos e divergentes = documento diferente.
        if t_rev and rev and rev != t_rev:
            continue
        if t_add and add and add != t_add:
            continue
        if t_session and session and session != t_session:
            continue
        rev_pen = 0 if t_rev == rev else 1
        add_pen = 0 if t_add == add else 1
        ses_pen = 0 if not t_session or not session or t_session == session else 2
        score = (rev_pen + add_pen, ses_pen, 0 if rev == t_rev and add == t_add else 1)
        if best is None or score < best:
            best = score
    return best


def validate_pdf_imo(path: Path, target: tuple[str, int, str, str, str]) -> bool:
    try:
        import fitz
    except Exception:
        return True
    try:
        doc = fitz.open(path)
        text = " ".join(doc.load_page(i).get_text("text") for i in range(min(4, len(doc))))
        doc.close()
    except Exception:
        return False
    if len(text.strip()) < 60:
        return True
    codes = _imo_codes(text)
    t_prefix, t_num, t_rev, t_add, t_session = target
    for prefix, num, rev, add, session in codes:
        if prefix != t_prefix or num != t_num:
            continue
        if t_rev and rev != t_rev:
            continue
        if t_add and add != t_add:
            continue
        if t_session and session and session != t_session:
            continue
        return True
    return False


def collect_imo(
    normas: list[dict[str, Any]],
    eval_dir: Path,
    status: dict[str, Any],
    manifest: dict[str, str],
) -> int:
    """Busca documentos IMO em acervos públicos de bandeiras (Panamá/Bahamas)."""
    index = fetch_imo_media_index(eval_dir)
    for item in index:
        item["codes"] = _imo_codes(f"{item.get('title', '')} {item.get('pdf', '')}")
    docs_dir = eval_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    jobs = []
    for idx, entry in enumerate(normas, start=1):
        if _clean_norma(entry["norma"]) in manifest:
            continue
        target = _imo_target(entry["norma"])
        if target is None:
            target = _imo_target(str(entry.get("requisito") or ""), max_pos=200)
        if target is None:
            continue
        key = f"imo-{idx}"
        label = _imo_code_label(target)
        dest = docs_dir / f"imo-{idx:03d}-{label}.pdf"
        rel = str(dest.relative_to(eval_dir)).replace("\\", "/")
        if (
            status.get(key, {}).get("status") == "baixado"
            and dest.exists()
            and validate_pdf_imo(dest, target)
        ):
            _manifest_add(manifest, entry["norma"], rel)
            continue
        scored = []
        for item in index:
            score = _imo_candidate_score(target, item["codes"])
            if score is None:
                continue
            scored.append((score, item))
        if not scored:
            status[key] = {"norma": entry["norma"], "status": "sem_candidato", "codigo": label}
            continue
        baseline_date = _parse_date(entry.get("data_publicacao"))

        def _sort(pair, baseline_date=baseline_date, entry=entry):
            score, item = pair
            item_date = _parse_date(item.get("date"))
            distance = (
                abs((item_date - baseline_date).days) if item_date and baseline_date else 1_000_000
            )
            return (*score, -_title_similarity(entry["norma"], item), distance)

        scored.sort(key=_sort)
        candidatos = [item for _score, item in scored[:4]]
        jobs.append((idx, entry["norma"], target, candidatos, dest, key))

    async def _run_jobs() -> int:
        ok = 0
        sem = asyncio.Semaphore(4)

        async def _run(job):
            nonlocal ok
            _idx, norma, target, candidatos, dest, key = job
            rel = str(dest.relative_to(eval_dir)).replace("\\", "/")
            info = {"norma": norma, "arquivo": rel}
            last_error = ""
            for cand in candidatos:
                info.update({"url": cand["pdf"], "fonte": cand["host"]})
                try:
                    await _download_one(cand["pdf"], dest, sem)
                    if not validate_pdf_imo(dest, target):
                        dest.unlink(missing_ok=True)
                        last_error = "pdf_sem_codigo"
                        continue
                    info["status"] = "baixado"
                    status[key] = info
                    _manifest_add(manifest, norma, rel)
                    ok += 1
                    return
                except Exception as exc:
                    dest.unlink(missing_ok=True)
                    last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            dest.unlink(missing_ok=True)
            if last_error == "pdf_sem_codigo":
                info["status"] = "pdf_sem_codigo"
            else:
                info["status"] = "erro"
                info["erro"] = last_error
            status[key] = info

        await asyncio.gather(*(_run(job) for job in jobs))
        return ok

    return asyncio.run(_run_jobs())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Baixa documentos do gabarito para avaliação.")
    parser.add_argument("--baseline", default=str(BASELINE))
    parser.add_argument("--eval-dir", default=str(EVAL_DIR))
    parser.add_argument(
        "--apenas",
        choices=("panama", "brasil_nr", "iacs", "lr", "imo", "todos"),
        default="todos",
        help="Fonte a coletar nesta execução (padrão: todos)",
    )
    args = parser.parse_args(argv)

    baseline = Path(args.baseline)
    eval_dir = Path(args.eval_dir)
    eval_dir.mkdir(parents=True, exist_ok=True)
    status_path = eval_dir / "busca_status.json"
    status: dict[str, Any] = {}
    if status_path.exists():
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except ValueError:
            status = {}

    normas = load_normas(baseline)
    manifest_path = eval_dir / "manifest.csv"
    manifest = load_manifest_map(manifest_path)
    validas = {re.sub(r"\s+", " ", n["norma"]).strip() for n in normas}
    manifest = {nome: arq for nome, arq in manifest.items() if nome in validas}

    if args.apenas in ("panama", "todos"):
        downloaded = collect_panama(normas, eval_dir, status, manifest)
        write_manifest(manifest, manifest_path)
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"Panamá: {downloaded} baixado(s) nesta execução | "
            f"manifesto com {len(manifest)} documento(s)"
        )

    if args.apenas in ("brasil_nr", "todos"):
        downloaded = collect_brasil_nr(normas, eval_dir, status, manifest)
        write_manifest(manifest, manifest_path)
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"Brasil NR: {downloaded} baixado(s) nesta execução | "
            f"manifesto com {len(manifest)} documento(s)"
        )

    if args.apenas in ("iacs", "todos"):
        downloaded = collect_iacs(normas, eval_dir, status, manifest)
        write_manifest(manifest, manifest_path)
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"IACS: {downloaded} baixado(s) nesta execução | "
            f"manifesto com {len(manifest)} documento(s)"
        )

    if args.apenas in ("lr", "todos"):
        downloaded = collect_lr(normas, eval_dir, status, manifest)
        write_manifest(manifest, manifest_path)
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"LR Class News: {downloaded} baixado(s) nesta execução | "
            f"manifesto com {len(manifest)} documento(s)"
        )

    if args.apenas in ("imo", "todos"):
        downloaded = collect_imo(normas, eval_dir, status, manifest)
        write_manifest(manifest, manifest_path)
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"IMO (acervos públicos): {downloaded} baixado(s) nesta execução | "
            f"manifesto com {len(manifest)} documento(s)"
        )

    counts: dict[str, int] = {}
    for info in status.values():
        counts[str(info.get("status"))] = counts.get(str(info.get("status")), 0) + 1
    print("Status:", counts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
