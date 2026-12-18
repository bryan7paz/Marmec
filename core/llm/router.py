"""LLM Router — seleção, retry, fallback e telemetria centralizados.

Regras de comportamento:
  - `generate(...)`: tenta o provedor ativo; em falha RECUPERÁVEL esgotada,
    segue a `fallback_chain` configurada (na ordem). Falhas FATAIS
    (config/auth/modelo) não geram retry no mesmo provedor.
  - `generate(provider_id=X, allow_fallback=False)`: testa EXCLUSIVAMENTE o
    provedor X — usado pelo teste individual do dashboard.
  - Provedores desabilitados, sem chave ou sem modelo são pulados.
  - Todo o ciclo é registrado em core/llm/telemetry (sem segredos no log).

A config vem de config/llm.yaml (mesmo arquivo de sempre):

    active: gemini
    fallback_chain: [gemini, nvidia, openai_compat]
    timeout_seconds: 120
    max_retries: 3
    backoff_base: 2.0
    providers:
      gemini: {enabled: true, model: gemini-3.5-flash}
      nvidia: {enabled: false, model: nvidia/nemotron-..., endpoint: ...}
"""

from __future__ import annotations

import random
import time
from typing import Any

from core.config import logger

from . import telemetry
from .errors import (
    LLMError,
    ProviderConfigError,
)
from .providers import (
    DEFAULT_FALLBACK_ORDER,
    DEFAULT_TIMEOUT,
    PROVIDER_CLASSES,
    BaseProvider,
    parse_json_text,
)


def _load_config() -> dict[str, Any]:
    """Lê config/llm.yaml. Definida aqui como fallback se a fachada não injetar."""
    import yaml

    from core.config import CONFIG_DIR

    path = CONFIG_DIR / "llm.yaml"
    if not path.exists():
        return {"active": "gemini", "providers": {}}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _get_env(key: str, fallback: str = "") -> str:
    """Env var primeiro, depois config/secrets.env (chaves do dashboard)."""
    import os

    if key in os.environ:
        return os.environ[key]
    from core.config import load_env

    return load_env().get(key, fallback)


class _Resolved:
    """Provedor resolvido (classe + config efetiva) pronto para chamada."""

    __slots__ = ("api_key", "base_url", "cls", "id", "model", "timeout")

    def __init__(
        self,
        pid: str,
        cls: type[BaseProvider],
        model: str,
        api_key: str,
        base_url: str,
        timeout: float,
    ) -> None:
        self.id = pid
        self.cls = cls
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout


class LLMRouter:
    """Roteador central: 1 provedor ativo + cadeia de fallback configurável."""

    def __init__(self) -> None:
        self.load_config_fn = _load_config  # injetável para testes
        self.get_env_fn = _get_env  # injetável para testes
        self.sleep_fn = time.sleep  # injetável para testes

    # ── Resolução de config ─────────────────────────────────────────

    def resolve(self, provider_id: str, cfg: dict[str, Any] | None = None) -> _Resolved:
        """Resolve um provedor em config efetiva.

        Levanta ProviderConfigError (fatal) quando faltam chave/modelo/classe.
        """
        cfg = cfg if cfg is not None else self.load_config_fn()
        providers_cfg = cfg.get("providers", {})
        p_cfg = providers_cfg.get(provider_id, {})

        cls = PROVIDER_CLASSES.get(provider_id)
        if cls is None:
            raise ProviderConfigError(f"Provedor '{provider_id}' não existe", provider=provider_id)
        if not p_cfg.get("enabled", True):
            raise ProviderConfigError(
                f"Provedor '{provider_id}' está desabilitado", provider=provider_id
            )

        model = (p_cfg.get("model") or "").strip()
        api_key = self.get_env_fn(cls.env_key, p_cfg.get("api_key", ""))
        base_url = p_cfg.get("endpoint") or p_cfg.get("base_url") or cls.default_base_url

        if not api_key:
            raise ProviderConfigError(
                f"API key não configurada para {provider_id}", provider=provider_id, model=model
            )
        if not model:
            raise ProviderConfigError(
                f"Modelo não configurado para {provider_id}", provider=provider_id, model=model
            )
        if cls.needs_base_url and not base_url:
            raise ProviderConfigError(
                f"Endpoint/base_url não configurada para {provider_id}",
                provider=provider_id,
                model=model,
            )

        timeout = float(
            p_cfg.get("timeout_seconds") or cfg.get("timeout_seconds") or DEFAULT_TIMEOUT
        )
        return _Resolved(provider_id, cls, model, api_key, base_url, timeout)

    def _chain(self, cfg: dict[str, Any], requested: str | None = None) -> list[str]:
        """Ordem de execução: pedido explícito > ativo > fallback_chain > defaults."""
        active = cfg.get("active", "gemini")
        chain_cfg = cfg.get("fallback_chain") or []
        head = requested or active
        chain = [head]
        for pid in chain_cfg:
            if pid not in chain:
                chain.append(pid)
        for pid in DEFAULT_FALLBACK_ORDER:
            if pid not in chain:
                chain.append(pid)
        return chain

    def _retry_policy(self, cfg: dict[str, Any]) -> tuple[int, float]:
        """(max_retries, backoff_base) da config, com defaults seguros."""
        try:
            retries = max(1, int(cfg.get("max_retries", 3)))
        except (TypeError, ValueError):
            retries = 3
        try:
            backoff = max(0.0, float(cfg.get("backoff_base", 2.0)))
        except (TypeError, ValueError):
            backoff = 2.0
        return retries, backoff

    # ── Geração ─────────────────────────────────────────────────────

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        provider_id: str | None = None,
        allow_fallback: bool = True,
    ) -> dict[str, Any]:
        """Gera um dict JSON estruturado.

        - provider_id: força um provedor específico (ignora o ativo).
        - allow_fallback=False: NÃO aciona fallback (teste individual).
        """
        cfg = self.load_config_fn()
        max_retries, backoff_base = self._retry_policy(cfg)
        chain = self._chain(cfg, requested=provider_id)
        if not allow_fallback:
            chain = chain[:1]

        first_error: LLMError | None = None
        previous_provider: str | None = None

        for position, pid in enumerate(chain):
            # Falha fatal no provedor PEDIDO e sem fallback permitido → propaga
            resolved = self._resolve_or_skip(pid, cfg)
            if resolved is None:
                if pid == provider_id and not allow_fallback:
                    raise ProviderConfigError(
                        f"Provedor '{pid}' indisponível para teste", provider=pid
                    )
                continue
            if previous_provider is None:
                previous_provider = pid

            fallback_used = position > 0
            for attempt in range(1, max_retries + 1):
                started = telemetry.measure()
                instance = resolved.cls()
                try:
                    logger.info(
                        "LLM: provedor=%s modelo=%s tentativa=%d/%d%s",
                        pid,
                        resolved.model,
                        attempt,
                        max_retries,
                        " (fallback)" if fallback_used else "",
                    )
                    resp = instance.call(
                        system_prompt,
                        user_prompt,
                        resolved.model,
                        resolved.api_key,
                        resolved.base_url,
                        resolved.timeout,
                    )
                    data = parse_json_text(resp.text)
                    event = telemetry.record_call(
                        provider=pid,
                        model=resolved.model,
                        duration_ms=telemetry.elapsed_ms(started),
                        attempts=attempt,
                        ok=True,
                        tokens_in=resp.tokens_in,
                        tokens_out=resp.tokens_out,
                        fallback_used=fallback_used,
                        json_valid=True,
                    )
                    logger.info(
                        "LLM OK: %s/%s em %dms (tentativa %d, tokens %s/%s)%s",
                        pid,
                        resolved.model,
                        event["duration_ms"],
                        attempt,
                        resp.tokens_in,
                        resp.tokens_out,
                        " [fallback]" if fallback_used else "",
                    )
                    return data
                except LLMError as exc:
                    duration = telemetry.elapsed_ms(started)
                    last_exc = exc
                    retryable = exc.recoverable
                    logger.warning(
                        "LLM falhou: %s/%s tentativa %d/%d (%dms) — %s%s",
                        pid,
                        resolved.model,
                        attempt,
                        max_retries,
                        round(duration),
                        type(exc).__name__,
                        f": {exc}" if str(exc) else "",
                    )
                    if retryable and attempt < max_retries:
                        delay = backoff_base ** (attempt - 1) + random.uniform(0, 0.5)
                        logger.info("LLM retry em %.1fs", delay)
                        self.sleep_fn(delay)
                        continue
                    telemetry.record_call(
                        provider=pid,
                        model=resolved.model,
                        duration_ms=duration,
                        attempts=attempt,
                        ok=False,
                        error=str(exc),
                        status_code=exc.status_code,
                        fallback_used=fallback_used,
                    )
                    break  # próximo provedor (ou propaga, se era o único)

            # Guarda o primeiro erro para propagar se a chain toda falhar
            if first_error is None and isinstance(locals().get("last_exc"), LLMError):
                first_error = locals()["last_exc"]
            elif first_error is None:
                first_error = LLMError(f"Provedor {pid} falhou", provider=pid)

        if first_error:
            raise first_error
        raise ProviderConfigError(
            "Nenhum provedor LLM disponível — habilite pelo menos um em config/llm.yaml"
        )

    def _resolve_or_skip(self, pid: str, cfg: dict[str, Any]) -> _Resolved | None:
        """resolve() que devolve None (com log) em vez de levantar em cadeias."""
        try:
            return self.resolve(pid, cfg)
        except ProviderConfigError as exc:
            logger.debug("Provedor %s pulado: %s", pid, exc)
            return None

    # ── Teste individual (sem fallback) ─────────────────────────────

    def test_provider(self, provider_id: str) -> dict[str, Any]:
        """Testa EXCLUSIVAMENTE o provedor pedido.

        Nunca aciona fallback. Retorna duração, modelo e erro classificado.
        """
        started = telemetry.measure()
        try:
            resolved = self.resolve(provider_id)
        except ProviderConfigError as exc:
            return {
                "ok": False,
                "provider": provider_id,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "duration_ms": round(telemetry.elapsed_ms(started)),
            }

        instance = resolved.cls()
        try:
            resp = instance.call(
                'Responda apenas com JSON válido: {"ok": true}',
                "teste de conexão",
                resolved.model,
                resolved.api_key,
                resolved.base_url,
                resolved.timeout,
                response_schema=None,  # teste NÃO usa o schema do pipeline
            )
            data = parse_json_text(resp.text)
            ok = data.get("ok") is True
            duration = round(telemetry.elapsed_ms(started))
            telemetry.record_call(
                provider=provider_id,
                model=resolved.model,
                duration_ms=duration,
                attempts=1,
                ok=ok,
                error=None if ok else 'resposta de teste não retornou {"ok": true}',
                tokens_in=resp.tokens_in,
                tokens_out=resp.tokens_out,
                json_valid=True,
            )
            result = {
                "ok": ok,
                "provider": provider_id,
                "model": resolved.model,
                "endpoint": resolved.base_url,
                "duration_ms": duration,
                "tokens_in": resp.tokens_in,
                "tokens_out": resp.tokens_out,
            }
            if not ok:
                result["error"] = 'resposta de teste não retornou {"ok": true}'
            return result
        except LLMError as exc:
            duration = round(telemetry.elapsed_ms(started))
            telemetry.record_call(
                provider=provider_id,
                model=resolved.model,
                duration_ms=duration,
                attempts=1,
                ok=False,
                error=str(exc),
                status_code=exc.status_code,
            )
            return {
                "ok": False,
                "provider": provider_id,
                "model": resolved.model,
                "error": str(exc)[:300],
                "error_type": type(exc).__name__,
                "recoverable": exc.recoverable,
                "status_code": exc.status_code,
                "duration_ms": duration,
            }

    # ── Listagem p/ dashboard ───────────────────────────────────────

    def list_providers(self) -> list[dict[str, Any]]:
        """Status de cada provedor + última tentativa (telemetria)."""
        cfg = self.load_config_fn()
        providers_cfg = cfg.get("providers", {})
        active = cfg.get("active", "gemini")
        stats = {e["provider"]: e for e in telemetry.recent_calls(50) if e.get("provider")}

        result = []
        for pid, cls in PROVIDER_CLASSES.items():
            p_cfg = providers_cfg.get(pid, {})
            api_key = self.get_env_fn(cls.env_key, p_cfg.get("api_key", ""))
            last = stats.get(pid)
            result.append(
                {
                    "id": pid,
                    "name": cls.name,
                    "enabled": p_cfg.get("enabled", True),
                    "active": pid == active,
                    "configured": bool(api_key),
                    "model": p_cfg.get("model", ""),
                    "endpoint": p_cfg.get("endpoint", cls.default_base_url),
                    "in_fallback_chain": pid in (cfg.get("fallback_chain") or []),
                    "last_call": (
                        {
                            "ok": last.get("ok"),
                            "error": last.get("error"),
                            "duration_ms": last.get("duration_ms"),
                            "attempts": last.get("attempts"),
                            "timestamp": last.get("timestamp"),
                        }
                        if last
                        else None
                    ),
                }
            )
        return result


# Singleton do router
router = LLMRouter()
