"""Implementações independentes de provedores LLM.

Cada provedor é uma classe isolada que implementa o mesmo contrato:

    call(system_prompt, user_prompt, model, api_key, base_url, timeout) -> LLMResponse

Características garantidas por contrato:
  - Nunca lança exceção crua do SDK: tudo é convertido em LLMError tipado.
  - Nunca lê configuração global: recebe tudo por parâmetro (testável).
  - Extrai tokens de uso quando o provedor disponibiliza.
  - Não conhece fallback, retry ou telemetria (responsabilidade do router).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, get_args

from .errors import (
    EmptyResponseError,
    InvalidJSONError,
    classify_exception,
    error_from_status,
)

DEFAULT_TIMEOUT = 120.0

# Sentinela: usa o schema do pipeline (RegulatoryAnalysis). ``None`` desativa o
# schema (teste de conexão do provedor, que espera apenas {"ok": true}).
_DEFAULT_RESPONSE_SCHEMA: Any = object()


@dataclass
class LLMResponse:
    """Resposta normalizada de qualquer provedor."""

    text: str
    duration_ms: float = 0.0
    tokens_in: int | None = None
    tokens_out: int | None = None
    raw: Any = field(default=None, repr=False)


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    """Primeiro objeto JSON (dict) embutido em ``raw``; None se não houver."""
    decoder = json.JSONDecoder()
    tentativas = 0
    for idx, ch in enumerate(raw):
        if ch != "{":
            continue
        tentativas += 1
        if tentativas > 20:  # evita custo quadrático em textos enormes
            break
        try:
            obj, _ = decoder.raw_decode(raw[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_json_text(text: str) -> dict[str, Any]:
    """Remove cercas de código e faz parse do JSON.

    Levanta InvalidJSONError (recuperável) quando não parseável.
    """
    raw = (text or "").strip()
    # Modelos de raciocínio (ex.: NVIDIA/DeepSeek-like) podem emitir o "pensamento"
    # antes do JSON: <think>...</think>.
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    if not raw:
        raise EmptyResponseError("resposta vazia do modelo")
    # Cercas de código (```json ... ```) que alguns modelos adicionam
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        # Texto antes/depois do JSON ("Aqui está o resultado: {...}"): tenta
        # extrair o primeiro objeto válido antes de gastar uma nova chamada.
        data = _extract_json_object(raw)
        if data is None:
            raise InvalidJSONError(f"JSON inválido na resposta: {exc}") from exc
    if not isinstance(data, dict):
        raise InvalidJSONError(f"JSON esperado era um objeto, recebido: {type(data).__name__}")
    return data


class BaseProvider:
    """Contrato comum dos provedores. Subclasses implementam `invoke`."""

    id: str = ""
    name: str = ""
    env_key: str = ""
    default_base_url: str = ""
    needs_base_url: bool = False

    def call(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        api_key: str,
        base_url: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        *,
        response_schema: Any = _DEFAULT_RESPONSE_SCHEMA,
    ) -> LLMResponse:
        """Executa a chamada. Erros sempre tipados (LLMError)."""
        try:
            return self.invoke(
                system_prompt,
                user_prompt,
                model,
                api_key,
                base_url,
                timeout,
                response_schema=response_schema,
            )
        except Exception as exc:
            raise classify_exception(exc, provider=self.id, model=model) from exc

    def invoke(  # pragma: no cover - implementado nas subclasses
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        api_key: str,
        base_url: str,
        timeout: float,
        *,
        response_schema: Any = _DEFAULT_RESPONSE_SCHEMA,
    ) -> LLMResponse:
        raise NotImplementedError


def structured_response_schema() -> type | None:
    """Schema Pydantic do pipeline (campos + enums permitidos).

    Import tardio para não criar ciclo ``core -> processor`` na importação.
    Só a ausência do módulo degrada para None; qualquer outro erro (ex.:
    schema quebrado) propaga em vez de enviar chamada sem schema.
    """
    try:
        from processor.schema import RegulatoryAnalysis
    except ImportError:  # pragma: no cover - defensivo
        return None
    return RegulatoryAnalysis


def structured_contract_text() -> str:
    """Contrato textual do JSON (campos + valores permitidos) gerado do schema.

    O modo ``json_object`` da API OpenAI-compatível não impõe schema; repetir o
    contrato no prompt de sistema garante o mesmo alinhamento do Gemini.
    """
    try:
        from processor.schema import RegulatoryAnalysis
    except ImportError:  # pragma: no cover - defensivo
        return ""

    lines = [
        "Formato de saída obrigatório: responda SOMENTE com um objeto JSON válido, "
        "com exatamente estas chaves:"
    ]
    for name, model_field in RegulatoryAnalysis.model_fields.items():
        enum_cls = next(
            (
                arg
                for arg in get_args(model_field.annotation)
                if isinstance(arg, type) and issubclass(arg, Enum)
            ),
            None,
        )
        if (
            enum_cls is None
            and isinstance(model_field.annotation, type)
            and issubclass(model_field.annotation, Enum)
        ):
            enum_cls = model_field.annotation
        desc = f" — {model_field.description}" if model_field.description else ""
        if enum_cls is not None:
            allowed = ", ".join(str(e.value) for e in enum_cls)
            lines.append(f"- {name}: use APENAS um destes valores: {allowed}{desc}")
        else:
            lines.append(f"- {name}: string ou null{desc}")
    return "\n".join(lines)


class GeminiProvider(BaseProvider):
    """Google Gemini via SDK google-genai (sucessor do google-generativeai)."""

    id = "gemini"
    name = "Google Gemini"
    env_key = "GOOGLE_API_KEY"
    needs_base_url = False

    def invoke(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        api_key: str,
        base_url: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        *,
        response_schema: Any = _DEFAULT_RESPONSE_SCHEMA,
    ) -> LLMResponse:
        import importlib
        import sys
        import time

        start = time.perf_counter()
        schema = (
            structured_response_schema()
            if response_schema is _DEFAULT_RESPONSE_SCHEMA
            else response_schema
        )

        # Import robusto: contorna conflito de namespace entre "google"
        # (google-auth/api-core) e o submódulo "google.genai" (google-genai).
        try:
            importlib.import_module("google")
            if "google.genai" not in sys.modules:
                importlib.import_module("google.genai")
            genai = sys.modules["google.genai"]
        except Exception:
            try:
                genai = importlib.import_module("google.genai")
            except Exception as exc:
                raise ImportError(f"não foi possível importar google.genai: {exc}") from exc

        types = genai.types
        client = genai.Client(api_key=api_key)

        response = client.models.generate_content(
            model=model,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=schema,
                http_options=types.HttpOptions(timeout=int(timeout * 1000)),
            ),
        )

        # Erros HTTP não-2xx chegam como exceção do SDK — o classificador
        # do BaseProvider converte (inclui 429 RESOURCE_EXHAUSTED).
        text = (getattr(response, "text", None) or "").strip()
        if not text:
            # Alguns modelos respondem com candidatos vazios (bloqueio/filtro)
            feedback = ""
            try:
                fb = response.candidates[0].feedback
                feedback = str(fb.block_reason or "")
            except Exception:
                pass
            raise EmptyResponseError(
                f"resposta vazia do Gemini (bloqueio/filtro: {feedback or 'desconhecido'})"
            )

        tokens_in = tokens_out = None
        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            tokens_in = getattr(usage, "prompt_token_count", None)
            tokens_out = getattr(usage, "candidates_token_count", None)

        return LLMResponse(
            text=text,
            duration_ms=(time.perf_counter() - start) * 1000,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            raw=response,
        )


class OpenAICompatProvider(BaseProvider):
    """Qualquer API compatível com OpenAI Chat Completions (NVIDIA NIM, OpenAI...)."""

    id = "openai_compat"
    name = "OpenAI Compatible"
    env_key = "OPENAI_API_KEY"
    needs_base_url = True

    def invoke(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        api_key: str,
        base_url: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        *,
        response_schema: Any = _DEFAULT_RESPONSE_SCHEMA,
    ) -> LLMResponse:
        import time

        from openai import APIStatusError, OpenAI

        start = time.perf_counter()
        # json_object não impõe schema: inclui o contrato do pipeline no system
        # prompt (exceto no teste de conexão, que espera apenas {"ok": true}).
        effective_system = system_prompt
        if response_schema is not None:
            contract = structured_contract_text()
            if contract:
                effective_system = f"{system_prompt}\n\n{contract}"
        client = OpenAI(
            api_key=api_key,
            base_url=base_url or self.default_base_url or None,
            timeout=timeout,
            max_retries=0,  # retry é responsabilidade do router
        )

        try:
            response = client.chat.completions.create(
                model=model,
                temperature=0.0,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": effective_system},
                    {"role": "user", "content": user_prompt},
                ],
            )
        except APIStatusError as exc:
            # httpx/OpenAI converte para APIStatusError com .status_code
            raise error_from_status(
                exc.status_code,
                str(exc),
                provider=self.id,
                model=model,
            ) from exc

        choice = response.choices[0] if response.choices else None
        text = (getattr(choice.message, "content", None) or "").strip() if choice else ""
        if not text:
            finish = getattr(choice, "finish_reason", None) if choice else None
            raise EmptyResponseError(
                f"resposta vazia de {self.name} (finish_reason: {finish or 'desconhecido'})"
            )

        tokens_in = tokens_out = None
        usage = getattr(response, "usage", None)
        if usage is not None:
            tokens_in = getattr(usage, "prompt_tokens", None)
            tokens_out = getattr(usage, "completion_tokens", None)

        return LLMResponse(
            text=text,
            duration_ms=(time.perf_counter() - start) * 1000,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            raw=response,
        )


class NvidiaProvider(OpenAICompatProvider):
    """NVIDIA NIM — endpoint padrão da API de integração NVIDIA."""

    id = "nvidia"
    name = "NVIDIA NIM"
    env_key = "NVIDIA_API_KEY"
    default_base_url = "https://integrate.api.nvidia.com/v1"
    needs_base_url = True


# ── Registry ────────────────────────────────────────────────────────
# Ordem = ordem sugerida de fallback quando a config não especifica chain.

PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
    GeminiProvider.id: GeminiProvider,
    NvidiaProvider.id: NvidiaProvider,
    OpenAICompatProvider.id: OpenAICompatProvider,
}

DEFAULT_FALLBACK_ORDER: list[str] = ["gemini", "nvidia", "openai_compat"]


def get_provider_class(provider_id: str) -> type[BaseProvider] | None:
    return PROVIDER_CLASSES.get(provider_id)
