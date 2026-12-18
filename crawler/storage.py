"""Local persistence for crawler state, downloads and the pending queue."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from core.config import logger
from core.fsutil import atomic_write_text

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "state"
DATA_DIR = BASE_DIR.parent / "data"
DOWNLOADS_SUBDIR = "downloads"

# Caracteres inválidos em nomes de arquivo (Windows) + controle
_INVALID = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_MAX_NAME = 80


def _ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _state_path(source_id: str) -> Path:
    return STATE_DIR / f"{source_id}.json"


def load_seen(source_id: str) -> set[str]:
    """Return the set of item hashes already seen for a source."""
    path = _state_path(source_id)
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        # Estado corrompido não pode impedir a coleta: guarda uma cópia e
        # recomeça (pior caso: baixa de novo; a fila deduplica por hash).
        logger.warning("Estado '%s' ilegível (%s) — recomeçando do zero", path.name, exc)
        with contextlib.suppress(OSError):
            path.replace(path.with_suffix(".corrompido.json"))
        return set()
    return set(data.get("seen", []))


def save_seen(source_id: str, seen: set[str]) -> None:
    _ensure_dirs()
    atomic_write_text(_state_path(source_id), json.dumps({"seen": sorted(seen)}, indent=2))


def item_hash(item: dict[str, Any]) -> str:
    """Stable hash of an item identity (title + url)."""
    raw = f"{item.get('source_id', '')}|{item.get('title', '')}|{item.get('url', '')}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sanitize_filename(title: str = "", url: str = "", ext: str = ".pdf") -> str:
    """Build a readable, filesystem-safe name (without the hash suffix).

    Order: cleaned title -> last meaningful URL segment -> "documento".
    """
    name = _INVALID.sub(" ", title or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        path = unquote(urlparse(url or "").path).rstrip("/")
        name = Path(path).stem if path else ""
        name = _INVALID.sub(" ", name)
        name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "documento"
    if len(name) > _MAX_NAME:
        name = name[:_MAX_NAME].rstrip(" .")
    if not name.lower().endswith(ext.lower()):
        name += ext
    return name


def download_dir(source_id: str) -> Path:
    """data/downloads/<fonte> — pasta segura para o usuário apagar."""
    return DATA_DIR / DOWNLOADS_SUBDIR / (source_id or "unknown")


def enqueue(item: dict[str, Any], content: bytes) -> dict[str, Any]:
    """Persist a downloaded document and metadata to the pending queue.

    Skips if the sha256 hash is already in the queue (deduplication).
    """
    _ensure_dirs()
    sha = hashlib.sha256(content).hexdigest()
    out_dir = download_dir(item.get("source_id", ""))
    out_dir.mkdir(parents=True, exist_ok=True)

    url = item.get("url", "")
    # PDF é detectado pelo conteúdo (%PDF-), não pela extensão da URL: links
    # sem .pdf (ex.: /document/123) também são salvos com a extensão correta.
    is_pdf = content.startswith(b"%PDF-")
    ext = ".pdf" if is_pdf else ".html"
    stem = sanitize_filename(item.get("title", ""), url, ext)[: -len(ext)]
    filename = f"{stem} [{sha[:8]}]{ext}"
    (out_dir / filename).write_bytes(content)

    queue_path = DATA_DIR / "queue.jsonl"
    if queue_path.exists():
        with queue_path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("sha256") == sha:
                    return {}  # already queued

    record = {
        **item,
        "sha256": sha,
        "local_path": str(out_dir / filename),
        "content_type": "pdf" if is_pdf else "html",
    }
    with queue_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record
