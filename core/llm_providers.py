"""Fachada de compatibilidade do gateway LLM.

Toda a lógica nova vive em core/llm/ (errors, providers, router, telemetry).
Este módulo mantém a API pública antiga para não quebrar os importers:

    generate_structured(system, user)          — ativo + fallback
    generate_structured(system, user, provider_id=X, allow_fallback=False)
    list_providers()                           — status + telemetria
    test_provider_single(id)                   — teste individual SEM fallback
    PROVIDERS / _get_env / _load_config        — compat com testes antigos
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from core.llm import telemetry
from core.llm.providers import PROVIDER_CLASSES
from core.llm.router import router

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "llm.yaml"

# IDs válidos (compat com api/routes que valida contra PROVIDERS)
PROVIDERS: dict[str, dict[str, Any]] = {
    pid: {
        "name": cls.name,
        "env_key": cls.env_key,
        "base_url": cls.default_base_url,
        "needs_base_url": cls.needs_base_url,
        "cls": cls,
    }
    for pid, cls in PROVIDER_CLASSES.items()
}


def _load_config() -> dict[str, Any]:
    """Lê config/llm.yaml e injeta no router (single source of truth)."""
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    else:
        cfg = {"active": "gemini", "providers": {}}
    router.load_config_fn = lambda: cfg
    return cfg


def _get_env(key: str, fallback: str = "") -> str:
    """Env var primeiro, depois config/secrets.env (chaves salvas no dashboard)."""
    import os

    if key in os.environ:
        return os.environ[key]
    from core.config import load_env

    return load_env().get(key, fallback)


# Injeta o leitor de env no router
router.get_env_fn = _get_env


def generate_structured(
    system_prompt: str,
    user_prompt: str,
    *,
    provider_id: str | None = None,
    allow_fallback: bool = True,
) -> dict[str, Any]:
    """Chama o LLM via router (retry + fallback + telemetria).

    provider_id       — força um provedor específico (ignora o ativo)
    allow_fallback    — False = testa EXCLUSIVAMENTE o provedor pedido
    """
    _load_config()
    return router.generate(
        system_prompt,
        user_prompt,
        provider_id=provider_id,
        allow_fallback=allow_fallback,
    )


def test_provider_single(provider_id: str) -> dict[str, Any]:
    """Teste individual de provedor — sem fallback, com duração/erro tipado."""
    _load_config()
    return router.test_provider(provider_id)


def list_providers() -> list[dict[str, Any]]:
    """Status dos provedores + última chamada (para o dashboard)."""
    _load_config()
    return router.list_providers()


def llm_stats(limit: int = 50) -> dict[str, Any]:
    """Telemetria agregada + últimas chamadas + histórico de fallback."""
    return {
        "aggregate": telemetry.aggregate_stats(),
        "recent": telemetry.recent_calls(limit),
        "fallback_history": telemetry.fallback_history(20),
    }
