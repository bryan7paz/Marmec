"""LLM Router: provedores independentes, fallback configurável e telemetria.

Módulos:
  errors     — hierarquia de erros tipados (fatal vs recuperável)
  providers  — implementações por provedor (Gemini, NVIDIA NIM, OpenAI-compat)
  router     — seleção, retry com backoff exponencial, fallback e telemetria
  telemetry  — registro estruturado das chamadas (dashboard + jsonl)
"""

from . import telemetry
from .errors import (
    EmptyResponseError,
    InvalidJSONError,
    LLMError,
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderConfigError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    SchemaMismatchError,
    classify_exception,
    error_from_status,
)
from .providers import (
    DEFAULT_FALLBACK_ORDER,
    DEFAULT_TIMEOUT,
    PROVIDER_CLASSES,
    BaseProvider,
    GeminiProvider,
    LLMResponse,
    NvidiaProvider,
    OpenAICompatProvider,
    parse_json_text,
)
from .router import LLMRouter, router

__all__ = [
    "DEFAULT_FALLBACK_ORDER",
    "DEFAULT_TIMEOUT",
    "PROVIDER_CLASSES",
    "BaseProvider",
    "EmptyResponseError",
    "GeminiProvider",
    "InvalidJSONError",
    "LLMError",
    "LLMResponse",
    "LLMRouter",
    "NvidiaProvider",
    "OpenAICompatProvider",
    "ProviderAuthError",
    "ProviderBadRequestError",
    "ProviderConfigError",
    "ProviderNotFoundError",
    "ProviderRateLimitError",
    "ProviderTimeoutError",
    "ProviderUnavailableError",
    "SchemaMismatchError",
    "classify_exception",
    "error_from_status",
    "parse_json_text",
    "router",
    "telemetry",
]
