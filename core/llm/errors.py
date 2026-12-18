"""Hierarquia de erros do LLM Router + classificação de recuperabilidade.

Erros FATAIS (não vale retry nem fallback — só corrigindo configuração):
  - ProviderConfigError   : sem API key ou sem modelo configurado
  - ProviderAuthError     : 401/403 — chave inválida ou sem permissão
  - ProviderNotFoundError : 404 — modelo inexistente ou endpoint incorreto
  - ProviderBadRequest    : 400 — requisição malformada (schema/prompt inválido)

Erros RECUPERÁVEIS (vale retry no mesmo provedor):
  - ProviderRateLimitError : 429
  - ProviderUnavailableError : 408/500/502/503 — indisponibilidade temporária
  - ProviderTimeoutError   : timeout de rede/cliente
  - EmptyResponseError     : resposta vazia do modelo
  - InvalidJSONError       : texto que não é JSON parseável
  - SchemaMismatchError    : JSON válido mas campos incompatíveis com o schema

A recuperação de schema/JSON pode usar um "repair call" (nova chamada pedindo
correção estruturada) antes de encaminhar para revisão humana.
"""

from __future__ import annotations

from typing import Any


class LLMError(Exception):
    """Base de todos os erros do LLM Router."""

    provider: str | None = None
    model: str | None = None
    status_code: int | None = None
    recoverable: bool = False
    fatal: bool = False

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.status_code = status_code


# ── Fatais (configuração/autenticação — retry não resolve) ──────────


class ProviderConfigError(LLMError):
    """Provedor sem API key ou sem modelo — erro de configuração."""

    fatal = True


class ProviderAuthError(LLMError):
    """HTTP 401/403 — chave inválida ou sem permissão."""

    fatal = True


class ProviderNotFoundError(LLMError):
    """HTTP 404 — modelo inexistente ou endpoint incorreto."""

    fatal = True


class ProviderBadRequestError(LLMError):
    """HTTP 400 — requisição rejeitada (payload/prompt/schema)."""

    fatal = True


# ── Recuperáveis (vale retry com backoff) ───────────────────────────


class ProviderRateLimitError(LLMError):
    """HTTP 429 — limite de requisições atingido."""

    recoverable = True


class ProviderUnavailableError(LLMError):
    """HTTP 408/500/502/503 — indisponibilidade temporária do serviço."""

    recoverable = True


class ProviderTimeoutError(LLMError):
    """Timeout do cliente HTTP ou do SDK."""

    recoverable = True


class EmptyResponseError(LLMError):
    """Modelo respondeu sem conteúdo útil."""

    recoverable = True


class InvalidJSONError(LLMError):
    """Texto de resposta não é JSON parseável."""

    recoverable = True


class SchemaMismatchError(LLMError):
    """JSON válido, mas campos incompatíveis com o schema esperado."""

    recoverable = True

    def __init__(
        self,
        message: str,
        *,
        issues: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(message, **kwargs)
        self.issues = issues or []


# ── Classificação de erros HTTP/SDK ─────────────────────────────────

_FATAL_STATUS = {400, 401, 403, 404}
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def error_from_status(
    status_code: int,
    message: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> LLMError:
    """Mapeia um status HTTP para a exceção tipada correspondente."""
    kwargs: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "status_code": status_code,
    }
    if status_code in (401, 403):
        return ProviderAuthError(message, **kwargs)
    if status_code == 404:
        return ProviderNotFoundError(message, **kwargs)
    if status_code == 400:
        return ProviderBadRequestError(message, **kwargs)
    if status_code == 429:
        return ProviderRateLimitError(message, **kwargs)
    if status_code in _RETRYABLE_STATUS:
        return ProviderUnavailableError(message, **kwargs)
    # Qualquer outro status: conservadoramente recuperável (rede instável)
    return ProviderUnavailableError(message, **kwargs)


def classify_exception(
    exc: Exception,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> LLMError:
    """Converte uma exceção crua (SDK/httpx) em LLMError tipado.

    Não lança: sempre retorna uma instância. Erros já tipados passam direto.
    """
    if isinstance(exc, LLMError):
        return exc

    kwargs: dict[str, Any] = {"provider": provider, "model": model}
    name = type(exc).__name__.lower()
    msg = str(exc)

    # Código HTTP estruturado do SDK (openai/httpx: status_code; google-genai: code).
    # É mais confiável do que procurar números na mensagem.
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool) and 400 <= value <= 599:
            return error_from_status(value, msg, provider=provider, model=model)

    # Timeout (httpx, openai, google-genai e genéricos)
    timeout_markers = ("timeout", "timed out", "deadline", "readtimeout", "connecttimeout")
    if any(m in name for m in ("timeout",)) or any(m in msg.lower() for m in timeout_markers):
        return ProviderTimeoutError(msg, **kwargs)

    # Rate limit explícito sem status (alguns SDKs)
    if "rate limit" in msg.lower() or "resource_exhausted" in msg.lower() or "quota" in msg.lower():
        return ProviderRateLimitError(msg, **kwargs)

    # Status HTTP embutido na mensagem (ex.: "404 NOT_FOUND", "503 UNAVAILABLE")
    import re

    # Só vale número HTTP no começo da mensagem ou depois de "http/status/code/error";
    # antes qualquer "450 tokens" ou "coluna 512" virava erro 4xx/5xx.
    m = re.search(
        r"(?:^|\bhttp(?:/\d(?:\.\d)?)?\s*|\b(?:status|code|error)\b\W{0,3})(4\d\d|5\d\d)\b",
        msg,
        re.IGNORECASE,
    )
    if m:
        return error_from_status(int(m.group(1)), msg, provider=provider, model=model)

    # Erros de conexão/rede
    network_markers = ("connection", "network", "unreachable", "dns", "ssl", "certificat")
    if any(mk in msg.lower() for mk in network_markers) or "connection" in name:
        return ProviderUnavailableError(msg, **kwargs)

    # JSON parse
    if "json" in name or "jsondecode" in name or "json" in msg.lower()[:60]:
        return InvalidJSONError(msg, **kwargs)

    # Desconhecido: tratável como indisponibilidade (retry então fallback)
    return ProviderUnavailableError(msg, **kwargs)
