"""Prompt builder: assembles the full prompt from config/prompt.yaml."""

from __future__ import annotations

from core.config import load_prompt

# Limite de caracteres do documento enviado ao modelo (~15-20 mil tokens).
# Documentos maiores perdem o meio (normalmente anexos), mas mantêm início e fim
# (título, data, escopo, disposições finais). Pode ser ajustado em prompt.yaml
# pela chave opcional ``max_doc_chars`` (0 = sem limite).
DEFAULT_MAX_DOC_CHARS = 60_000
_HEAD_RATIO = 0.75

# Repetido DEPOIS do documento: em textos longos o modelo "esquece" o que foi
# pedido no início (instruções ficam a milhares de tokens de distância).
LEMBRETE_FINAL = (
    "Lembrete final: responda SOMENTE com o objeto JSON pedido, sem texto extra. "
    "Use apenas os códigos permitidos para assunto, aplicacao e status. "
    "Se aplicacao for NP, acao_sugerida deve ser null. "
    "Escreva item, itens_modificados e acao_sugerida em português do Brasil e "
    "mantenha norma e requisito como aparecem no documento. "
    "Não invente dados: use null quando a informação não estiver no documento."
)


def _truncate_document(text: str, limit: int) -> str:
    """Mantém início e fim quando o texto passa de ``limit`` caracteres."""
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * _HEAD_RATIO)
    tail = limit - head
    omitted = len(text) - head - tail
    marker = f"\n\n[... {omitted} caracteres do trecho intermediário omitidos por tamanho ...]\n\n"
    return text[:head] + marker + text[len(text) - tail :]


def build_prompt(document_text: str) -> tuple[str, str]:
    """Compose the system + instructions + document for the LLM.

    Returns:
        (system_prompt, user_prompt) tuple.
    """
    cfg = load_prompt()

    system = cfg.get("system", "")
    contexto = cfg.get("contexto_empresa", "")
    instrucoes = cfg.get("instrucoes", "")
    legenda_assunto = cfg.get("legenda_assunto", "")
    legenda_aplicacao = cfg.get("legenda_aplicacao", {})
    legenda_status = cfg.get("legenda_status", {})
    regras = cfg.get("regras_duras", "")

    legenda_aplicacao_text = "\n".join(f"  {k}: {v}" for k, v in legenda_aplicacao.items())
    legenda_status_text = "\n".join(f"  {k}: {v}" for k, v in legenda_status.items())

    system_prompt = (
        f"{system}\n\n"
        f"{contexto}\n\n"
        f"{instrucoes}\n\n"
        f"Legenda de Assunto:\n{legenda_assunto}\n\n"
        f"Legenda de Aplicação:\n{legenda_aplicacao_text}\n\n"
        f"Legenda de Status:\n{legenda_status_text}\n\n"
        f"{regras}"
    )

    try:
        limit = int(cfg.get("max_doc_chars", DEFAULT_MAX_DOC_CHARS))
    except (TypeError, ValueError):
        limit = DEFAULT_MAX_DOC_CHARS
    documento = _truncate_document(document_text, limit)
    lembrete = cfg.get("lembrete_final", LEMBRETE_FINAL)

    user_prompt = f"Documento a analisar:\n\n{documento}\n\n---\n{lembrete}"

    return system_prompt, user_prompt
