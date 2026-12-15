"""Testes REAIS de provedores — executados SOMENTE com credenciais disponíveis.

Rodar explicitamente:
    pytest tests/real_api -m real_api -v

Sem credenciais, tudo é SKIP (não falha, não custa nada).
Credenciais lidas de: os.environ ou config/secrets.env (GOOGLE_API_KEY / NVIDIA_API_KEY).

ATENÇÃO: estes testes consomem cota gratuita dos provedores. Nunca são
executados pela suíte padrão (`pytest tests` sem -m real_api).
"""

from __future__ import annotations

import os
import time

import pytest
from core.config import load_env
from core.llm_providers import test_provider_single as _test_provider_single

pytestmark = [pytest.mark.real_api, pytest.mark.slow]


def _has_credential(env_key: str) -> bool:
    if os.environ.get(env_key):
        return True
    val = load_env().get(env_key, "")
    return bool(val and not val.startswith("your_"))


requires_google = pytest.mark.skipif(
    not _has_credential("GOOGLE_API_KEY"), reason="GOOGLE_API_KEY não configurada"
)
requires_nvidia = pytest.mark.skipif(
    not _has_credential("NVIDIA_API_KEY"), reason="NVIDIA_API_KEY não configurada"
)

# Erros transitórios do provedor (o gateway já repete em produção)
_TRANSIENT_MARKERS = ("503", "504", "503 UNAVAILABLE", "high demand", "temporarily")


def _provider_with_retry(provider: str, attempts: int = 3) -> dict:
    """Chama o provedor real, repetindo apenas falhas transitórias."""
    result: dict = {}
    for attempt in range(1, attempts + 1):
        result = _test_provider_single(provider)
        if result.get("ok"):
            return result
        error = str(result.get("error", ""))
        if not any(marker in error for marker in _TRANSIENT_MARKERS):
            return result
        if attempt < attempts:
            time.sleep(3 * attempt)
    return result


@requires_google
def test_gemini_real_connection():
    """Conexão individual com Gemini — sem fallback (fase 3)."""
    result = _provider_with_retry("gemini")
    assert result["ok"] is True, f"Gemini falhou: {result.get('error')}"
    assert result["duration_ms"] > 0
    assert result["model"]


@requires_nvidia
def test_nvidia_real_connection():
    """Conexão individual com NVIDIA NIM — sem fallback (fase 3)."""
    result = _provider_with_retry("nvidia")
    assert result["ok"] is True, f"NVIDIA falhou: {result.get('error')}"
    assert result["duration_ms"] > 0
    assert result["model"]


@requires_google
def test_gemini_structured_output():
    """Resposta estruturada real: JSON válido com as chaves esperadas."""
    from core.llm_providers import generate_structured

    data = generate_structured(
        'Responda apenas JSON: {"norma": str, "status": "R" | "N"}',
        "Norma: Circular MMC-999 de teste. Classifique como R.",
        provider_id="gemini",
        allow_fallback=False,
    )
    assert "norma" in data
