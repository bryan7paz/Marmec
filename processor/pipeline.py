"""End-to-end processing pipeline: queue -> extract -> prompt -> LLM -> normalize.

Novidades do LLM Router (fase 5):
  - Recuperação de respostas inválidas: 1 repair call listando os campos
    errados e os valores aceitos; valida de novo.
  - Nada é "aparentemente correto": campos irrecuperáveis ficam None e são
    anotados em raw_json (validation_issues) para revisão humana — o registro
    entra com status_validacao="pendente" como sempre.
  - Se a norma (campo crítico) não vier nem com repair, o documento é
    descartado (DocumentoIgnoradoError) em vez de inventar norma.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .extract import extract_from_file
from .gateway import generate_structured
from .normalizer import normalize
from .prompt_builder import build_prompt
from .schema import RegulatoryAnalysis

QUEUE_PATH = Path(__file__).resolve().parent.parent / "data" / "queue.jsonl"

# Texto mínimo para justificar uma chamada de LLM (páginas de navegação/404
# extraem quase nada — descartar antes de gastar cota)
MIN_TEXT_CHARS = 200

# Texto máximo enviado ao LLM (truncar documentos longos para evitar timeout)
# 8000 chars ~ 2000 tokens, bem dentro do limite de context window
MAX_TEXT_CHARS = 8000

MAX_REPAIR_CALLS = 1


class DocumentoIgnoradoError(ValueError):
    """Documento descartado por qualidade (sem texto ou sem norma identificada).

    Diferente de erros transitórios (LLM fora do ar, cota), este documento
    nunca vai melhorar: a fila deve descartá-lo em vez de reprocessar.
    """


def process_record(record: dict[str, Any]) -> dict[str, Any]:
    """Process a single queued record into a structured analysis dict."""
    text = extract_from_file(record["local_path"], record.get("content_type", "html"))
    if len(text.strip()) < MIN_TEXT_CHARS:
        raise DocumentoIgnoradoError(
            f"texto extraído muito curto ({len(text.strip())} chars) — página sem conteúdo"
        )
    # Truncar texto longo para evitar timeout no LLM
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + "\n\n[...truncado...]"
    system_prompt, user_prompt = build_prompt(text)

    # 1ª chamada
    raw = generate_structured(system_prompt, user_prompt)
    analysis, issues = normalize(raw)

    # Loop de recuperação: informa os campos errados e pede correção estruturada
    if issues:
        raw, analysis, issues = _repair_loop(raw, analysis, issues, system_prompt, user_prompt)

    if not (getattr(analysis, "norma", None) or "").strip():
        raise DocumentoIgnoradoError("LLM não identificou a norma do documento")

    result = analysis.model_dump()
    result.update(
        {
            "source_id": record.get("source_id", ""),
            "source_name": record.get("source_name", ""),
            "url_origem": record.get("url", ""),
            "documento_hash": record.get("sha256", ""),
        }
    )
    # Transparência: issues irrecuperáveis vão para revisão humana via raw_json
    if issues:
        result["validation_issues"] = [i.to_dict() for i in issues]
    return result


def _repair_loop(
    raw: dict[str, Any],
    analysis: RegulatoryAnalysis,
    issues: list,
    system_prompt: str,
    user_prompt: str,
) -> tuple[dict[str, Any], RegulatoryAnalysis, list]:
    """Tenta recuperar campos inválidos com até MAX_REPAIR_CALLS chamadas.

    Estratégia:
      1. Expõe os campos incorretos e os valores aceitos;
      2. Repete o trecho do documento (mesmo user_prompt) para reancoragem;
      3. Revalida com o normalizer;
      4. Se ainda houver issues, devolve o resultado parcial (campos None)
         + issues — chamador marca para revisão humana.
    """
    from core.config import logger

    for repair_n in range(1, MAX_REPAIR_CALLS + 1):
        issue_lines = "\n".join(
            f"  - campo '{i.field}': você devolveu \"{i.received}\" ({i.reason})" for i in issues
        )
        repair_prompt = (
            "Sua resposta anterior tinha campos inválidos. Corrija-os e devolva "
            "NOVAMENTE o objeto JSON completo, mantendo os campos corretos:\n"
            f"{issue_lines}\n\n"
            "Regras: use APENAS os valores permitidos em cada campo; se a "
            "informação não estiver no documento, use null. Não invente dados."
        )
        try:
            raw_fixed = generate_structured(
                system_prompt, f"{repair_prompt}\n\n--- Documento ---\n{user_prompt}"
            )
        except Exception as exc:
            logger.warning("Repair call %d falhou: %s", repair_n, exc)
            break

        analysis_fixed, issues_fixed = normalize(raw_fixed)
        if not issues_fixed:
            logger.info("Repair call %d recuperou todos os campos inválidos", repair_n)
            return raw_fixed, analysis_fixed, []
        raw, analysis, issues = raw_fixed, analysis_fixed, issues_fixed

    logger.warning(
        "Resposta com %d campo(s) irrecuperável(is) — encaminhando para revisão humana",
        len(issues),
    )
    return raw, analysis, issues


def read_queue() -> list[dict[str, Any]]:
    if not QUEUE_PATH.exists():
        return []
    records = []
    with QUEUE_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def process_all() -> list[dict[str, Any]]:
    results = []
    for record in read_queue():
        try:
            results.append(process_record(record))
        except Exception as exc:
            print(f"[processor] error on {record.get('url')}: {exc}")
    return results


if __name__ == "__main__":
    out = process_all()
    print(json.dumps(out, ensure_ascii=False, indent=2))
