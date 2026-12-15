"""Normalização da resposta do LLM contra o schema Pydantic.

Agora retorna (analysis, issues): nunca mascara erro silenciosamente.
Cada campo inválido vira um "issue" descritivo que:
  1. zera o campo no resultado (não inventa valor);
  2. alimenta o loop de recuperação (repair call) do pipeline;
  3. é anotado em raw_json para revisão humana quando irrecuperável.
"""

from __future__ import annotations

import re
from typing import Any

from .schema import Assunto, RegulatoryAnalysis

ENUM_FIELDS = ("aplicacao", "status", "assunto")

ENUM_ALIASES: dict[str, dict[str, str]] = {
    # Variações que aparecem no histórico da planilha da equipe
    "aplicacao": {"d": "D", "i": "I", "np": "NP", "d/i": "D"},
    "status": {"r": "R", "n": "N", "revisão": "R", "revisao": "R", "novo": "N", "nova": "N"},
    "assunto": {e.value.lower(): e.value for e in Assunto},
}

DATE_FIELDS = ("data_publicacao", "entrada_em_vigor")


class ValidationIssue:
    """Campo inválido na resposta do LLM (alimenta repair e revisão humana)."""

    def __init__(self, field: str, received: Any, reason: str) -> None:
        self.field = field
        self.received = received
        self.reason = reason

    def to_dict(self) -> dict[str, Any]:
        return {"field": self.field, "received": str(self.received)[:200], "reason": self.reason}


def _coerce_enum(field: str, value: Any) -> tuple[str | None, ValidationIssue | None]:
    """Tenta converter o valor bruto para o código canônico do enum."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    raw = str(value).strip()
    aliases = ENUM_ALIASES.get(field, {})
    # 1) exato (case-insensitive)
    low = raw.lower()
    if low in aliases:
        return aliases[low], None
    # 2) sigla no começo da string ("R - Revisão" → "R")
    m = re.match(r"^([A-Za-z]{1,3})\b", raw)
    if m and m.group(1).lower() in aliases:
        return aliases[m.group(1).lower()], None
    # 3) apelidos dentro da string ("Revisão geral do guideline" → R)
    for alias, code in aliases.items():
        if len(alias) > 2 and alias in low:
            return code, None
    valid = sorted(set(aliases.values()))
    return None, ValidationIssue(field, value, f"valor fora de {valid}")


def _coerce_date(field: str, value: Any) -> tuple[str | None, ValidationIssue | None]:
    """Normaliza datas para AAAA-MM-DD (aceita DD/MM/AAAA e AAAA-MM-DD)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    s = str(value).strip()
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if not m:
        m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
        if m:
            s = f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
            return s, None
        return None, ValidationIssue(
            field, value, "formato de data não reconhecido (use AAAA-MM-DD)"
        )
    try:
        from datetime import date as _date

        d = _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return d.isoformat(), None
    except ValueError:
        return None, ValidationIssue(field, value, "data inválida (mês/dia fora do calendário)")


def normalize(raw: dict[str, Any]) -> tuple[RegulatoryAnalysis, list[ValidationIssue]]:
    """Valida e normaliza a resposta bruta do LLM.

    Retorna (analysis, issues). Campos com issue ficam None no analysis —
    NUNCA recebem valor inventado. Chamador decide: repair ou revisão humana.
    """
    data: dict[str, Any] = {}
    issues: list[ValidationIssue] = []

    for field_name in RegulatoryAnalysis.model_fields:
        if field_name not in raw:
            continue
        value = raw[field_name]

        # Listas viram texto (ex.: o LLM devolve itens como array em vez de string)
        if isinstance(value, list) and field_name not in ENUM_FIELDS:
            value = (
                "; ".join(
                    str(v).strip() for v in value if v is not None and str(v).strip()
                )
                or None
            )

        if field_name in ENUM_FIELDS:
            coerced, issue = _coerce_enum(field_name, value)
            if issue:
                issues.append(issue)
            data[field_name] = coerced
        elif field_name in DATE_FIELDS:
            coerced, issue = _coerce_date(field_name, value)
            if issue:
                issues.append(issue)
            data[field_name] = coerced
        elif isinstance(value, str):
            data[field_name] = value.strip() or None
        else:
            data[field_name] = value

    # Regra dura do prompt.yaml: se aplicacao = "NP", acao_sugerida = null.
    # O campo não fica "perdido": a limpeza é derivada da classificação.
    if data.get("aplicacao") == "NP":
        data["acao_sugerida"] = None

    return RegulatoryAnalysis(**data), issues


def validate_schema(raw: dict[str, Any]) -> tuple[bool, list[ValidationIssue]]:
    """Verificação leve: o dict cru satisfaria o schema? (para o router)"""
    _, issues = normalize(raw)
    return not issues, issues
