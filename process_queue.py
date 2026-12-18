"""Process all queued documents and persist to the database.

Skips documents whose hash is already persisted (idempotent).
After processing, compacts the queue file (removes processed entries).

Can be run standalone or imported as a module.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

from api import models, persistence
from api.database import Base, SessionLocal, engine
from core.config import logger
from core.fsutil import atomic_write_text
from core.llm.errors import (
    LLMError,
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderConfigError,
    ProviderNotFoundError,
)
from core.pipeline_state import pipeline_state
from processor import pipeline
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

QUEUE_PATH = Path(__file__).resolve().parent / "data" / "queue.jsonl"

# Erros de configuração do provedor: não adianta tentar o próximo documento —
# todos falhariam pelo mesmo motivo. A fila é interrompida e preservada.
FATAL_PROVIDER_ERRORS = (
    ProviderConfigError,
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderBadRequestError,
)


def _to_iso(value: str | None) -> date | None:
    """Parse ``AAAA-MM-DD``, returning None on empty/invalid input."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _log_rejected(record: dict, reason: str) -> None:
    """Registra em ``data/rejected.jsonl`` o documento descartado por qualidade.

    Sem isso, um PDF escaneado (sem texto) ou uma página sem norma some da fila
    sem deixar rastro; com o registro, a equipe consegue revisar e reprocessar
    manualmente (ex.: OCR ou upload manual).
    """
    entry = {
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "sha256": record.get("sha256", ""),
        "title": record.get("title", ""),
        "url": record.get("url", ""),
        "source_id": record.get("source_id", ""),
        "local_path": record.get("local_path", ""),
        "reason": reason,
    }
    try:
        path = QUEUE_PATH.parent / "rejected.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("Não foi possível registrar documento rejeitado: %s", exc)


def process_queue(
    date_from: str | None = None,
    date_to: str | None = None,
) -> int:
    """Process the queue and return the number of records persisted.

    When a period (``date_from``/``date_to``, AAAA-MM-DD) is given,
    records whose publication date extracted by the AI falls outside the
    period are discarded instead of persisted.
    """
    df = _to_iso(date_from)
    dt = _to_iso(date_to)
    Base.metadata.create_all(bind=engine)

    records = pipeline.read_queue()
    db = SessionLocal()
    try:
        existing = {
            h for (h,) in db.execute(select(models.RegulatoryAnalysis.documento_hash)).all() if h
        }
    finally:
        db.close()

    processed = 0
    processed_hashes: list[str] = []
    filtered_out = 0

    for record in records:
        sha = record.get("sha256", "")
        if sha in existing:
            # Já está no banco: sai da fila (antes ficava para sempre, inflando
            # o contador de pendentes a cada execução).
            processed_hashes.append(sha)
            continue
        try:
            raw = pipeline.process_record(record)
        except pipeline.DocumentoIgnoradoError as exc:
            # Qualidade ruim (sem texto / sem norma): descarta da fila
            logger.warning("Descartando %s: %s", record.get("title"), exc)
            _log_rejected(record, str(exc))
            processed_hashes.append(sha)
            continue
        except FATAL_PROVIDER_ERRORS as exc:
            # Erro de configuração/autenticação/modelo: interrompe a fila.
            # O documento atual e os restantes permanecem para reprocessar
            # depois de corrigir a configuração do provedor.
            provider = getattr(exc, "provider", None) or "desconhecido"
            msg = (
                f"Fila interrompida por erro de configuração do provedor "
                f"'{provider}' ({type(exc).__name__}): {str(exc)[:300]}"
            )
            logger.error(msg)
            pipeline_state.add_error(msg)
            break
        except LLMError as exc:
            # Erro tipado transitório (indisponibilidade/rate limit esgotados):
            # mantém o item na fila e segue para os próximos documentos.
            logger.warning(
                "LLM %s ao processar %s — item mantido na fila: %s",
                type(exc).__name__,
                record.get("title"),
                str(exc)[:200],
            )
            continue
        except Exception as exc:
            # Erro inesperado (IO/bug): mantém na fila para investigação.
            logger.warning("Erro processando %s: %s", record.get("title"), exc)
            continue

        row = persistence.build_row(raw)
        # Filtro de período pós-IA: a data extraída pelo LLM agora é
        # conhecida — descarta o que está fora do período solicitado.
        pub = raw.get("data_publicacao")
        if (df or dt) and pub:
            try:
                pd_ = date.fromisoformat(str(pub)[:10])
                out_of_range = (df and pd_ < df) or (dt and pd_ > dt)
            except ValueError:
                out_of_range = False
            if out_of_range:
                logger.info("Descartando %s: fora do período (%s)", record.get("title"), pub)
                processed_hashes.append(sha)
                filtered_out += 1
                continue
        persisted = False
        db = SessionLocal()
        try:
            db.add(row)
            db.commit()
            persisted = True
        except IntegrityError:
            db.rollback()
            logger.info("Documento já persistido (duplicado): %s", record.get("title"))
        except Exception as exc:
            # Falha de banco em UM documento não pode derrubar a fila inteira:
            # mantém o item na fila e segue com os próximos.
            db.rollback()
            msg = f"Falha ao gravar '{record.get('title')}' no banco: {str(exc)[:200]}"
            logger.error(msg)
            pipeline_state.add_error(msg)
            continue
        finally:
            db.close()
        existing.add(sha)  # evita gravar de novo se o mesmo hash aparecer outra vez
        processed_hashes.append(sha)
        if not persisted:
            continue
        processed += 1
        logger.info(
            "[ok] %s | %s/%s",
            raw.get("norma") or record.get("title"),
            raw.get("status"),
            raw.get("aplicacao"),
        )

    # Compact queue: remove processed entries
    if QUEUE_PATH.exists() and processed_hashes:
        _compact_queue(processed_hashes)

    logger.info(
        "Processados: %d (fila total: %d, fora do período: %d)",
        processed,
        len(records),
        filtered_out,
    )
    return processed


def _compact_queue(processed_hashes: list[str]) -> None:
    """Remove processed entries from queue.jsonl."""
    # utf-8 explícito: no Windows o padrão é cp1252 e corromperia títulos com
    # acento. A gravação é atômica para a fila nunca ficar truncada.
    with open(QUEUE_PATH, encoding="utf-8") as f:
        all_lines = [line.strip() for line in f if line.strip()]

    done = set(processed_hashes)
    remaining = []
    for line in all_lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            remaining.append(line)  # linha ilegível: preserva para inspeção
            continue
        if entry.get("sha256", "") not in done:
            remaining.append(line)

    atomic_write_text(QUEUE_PATH, "".join(line + "\n" for line in remaining))

    logger.info("Fila compactada: %d -> %d entradas", len(all_lines), len(remaining))


if __name__ == "__main__":
    process_queue()
