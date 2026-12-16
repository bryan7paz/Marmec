"""Telemetria do LLM Router — registro estruturado das chamadas.

Grava em memória (ring buffer, para o dashboard) e em data/logs/llm_calls.jsonl
(histórico). NUNCA registra: documento completo, prompt, API key — apenas
metadados (provedor, modelo, duração, tentativas, tokens, erros truncados).
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.config import logger

MEMORY_SIZE = 200
LOG_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "logs"

_lock = threading.Lock()
_recent: deque[dict[str, Any]] = deque(maxlen=MEMORY_SIZE)


def record_call(
    *,
    provider: str,
    model: str,
    duration_ms: float,
    attempts: int,
    ok: bool,
    error: str | None = None,
    status_code: int | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    fallback_used: bool = False,
    json_valid: bool | None = None,
    schema_valid: bool | None = None,
    recovered: bool = False,
) -> dict[str, Any]:
    """Registra uma chamada LLM (ou tentativa final) e retorna o evento."""
    event: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "provider": provider,
        "model": model,
        "duration_ms": round(duration_ms),
        "attempts": attempts,
        "ok": ok,
        "error": (error or "")[:300] or None,
        "status_code": status_code,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "fallback_used": fallback_used,
        "json_valid": json_valid,
        "schema_valid": schema_valid,
        "recovered": recovered,
    }
    with _lock:
        _recent.appendleft(event)
    _persist(event)
    return event


def _persist(event: dict[str, Any]) -> None:
    """Apêndice em data/logs/llm_calls.jsonl (best-effort, nunca quebra o fluxo)."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / "llm_calls.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception as exc:  # pragma: no cover - I/O best-effort
        logger.debug("Telemetria LLM não persistida: %s", exc)


def recent_calls(limit: int = 50) -> list[dict[str, Any]]:
    """Últimas chamadas registradas (mais recente primeiro)."""
    with _lock:
        return list(_recent)[: max(0, limit)]


def fallback_history(limit: int = 20) -> list[dict[str, Any]]:
    """Chamadas que usaram fallback (mais recente primeiro)."""
    with _lock:
        events = [e for e in _recent if e.get("fallback_used")]
    return events[: max(0, limit)]


def aggregate_stats() -> dict[str, Any]:
    """Estatísticas agregadas do buffer em memória."""
    with _lock:
        events = list(_recent)
    total = len(events)
    if not total:
        return {"total": 0}
    ok = sum(1 for e in events if e.get("ok"))
    durations = [e["duration_ms"] for e in events if e.get("ok")]
    return {
        "total": total,
        "ok": ok,
        "failed": total - ok,
        "avg_duration_ms": round(sum(durations) / len(durations)) if durations else None,
        "fallback_used": sum(1 for e in events if e.get("fallback_used")),
        "recovered": sum(1 for e in events if e.get("recovered")),
    }


def measure() -> float:
    """Retorna time.perf_counter() — helper para medir duração."""
    return time.perf_counter()


def elapsed_ms(start: float) -> float:
    """Duração em ms desde `start` (de measure())."""
    return (time.perf_counter() - start) * 1000
