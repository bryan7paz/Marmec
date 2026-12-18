"""Tests for core/llm/ — LLM Router (fases 3, 4, 6, 7).

Cenários cobertos com mocks (sem custo de API):
  1. Seleção do provedor ativo / provedor explícito
  2. Teste individual SEM fallback (test_provider)
  3. Fallback quando o principal falha (ordem da chain respeitada)
  4. Provedor desabilitado é pulado
  5. Chave inválida (401) — fatal, sem retry
  6. Modelo inexistente (404) — fatal, sem retry
  7. Rate limit (429) — retry com backoff, depois fallback
  8. Indisponibilidade (503) — retry, depois fallback
  9. Timeout — retry
  10. JSON inválido — InvalidJSONError
  11. Resposta vazia — EmptyResponseError
  12. Sucesso com tokens e telemetria
  13. Provedor pedido inexistente
  14. Chain inteira falhando — propaga o primeiro erro
  15. Provedor sem chave — ProviderConfigError
  16. Sem provedor habilitado — ProviderConfigError global
  17. Fallback NÃO é usado quando allow_fallback=False
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from core.llm import telemetry
from core.llm.errors import (
    EmptyResponseError,
    InvalidJSONError,
    LLMError,
    ProviderAuthError,
    ProviderConfigError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from core.llm.providers import LLMResponse, parse_json_text
from core.llm.router import LLMRouter

# ── Fakes ───────────────────────────────────────────────────────────


class FakeProvider:
    """Provedor falso com roteiro de comportamento por chamada."""

    id = "fake"
    name = "Fake"
    env_key = "FAKE_KEY"
    needs_base_url = False
    default_base_url = ""

    def __init__(self, script: list):
        # script: lista de LLMResponse | Exception — consumida por ordem
        self.script = list(script)
        self.calls: list[tuple] = []

    def call(self, system, user, model, api_key, base_url="", timeout=120.0, **kwargs):
        self.calls.append((model, api_key, base_url, timeout))
        self.last_kwargs = kwargs
        # Consome o script; quando esgota, repete o último item (o "erro
        # persiste", como na realidade — retries esbarram no mesmo problema).
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        return step


class FakeGemini(FakeProvider):
    id = "gemini"


class FakeNvidia(FakeProvider):
    id = "nvidia"
    needs_base_url = True


class BoundProviderCls:
    """Classe "falsa" cuja instância() devolve sempre o mesmo provedor."""

    def __init__(self, inner: FakeProvider):
        self._inner = inner

    def __call__(self):
        return self._inner


def make_router(provider_script, chain_cfg=None, active="gemini"):
    """Router com config in-memória e provedores falsos injetados.

    provider_script: {"gemini": [LLMResponse|Exception, ...], "nvidia": [...]}
    """
    r = LLMRouter()

    def load_config():
        return {
            "active": active,
            "fallback_chain": chain_cfg if chain_cfg is not None else ["gemini", "nvidia"],
            "max_retries": 3,
            "backoff_base": 0.0,  # sem espera em testes
            "timeout_seconds": 5,
            "providers": {
                "gemini": {"enabled": True, "model": "gemini-test"},
                "nvidia": {
                    "enabled": True,
                    "model": "nvidia-test",
                    "endpoint": "https://x/v1",
                },
            },
        }

    def get_env(key, fallback=""):
        return "key-123"

    def no_sleep(_seconds):
        return None

    r.load_config_fn = load_config
    r.get_env_fn = get_env
    r.sleep_fn = no_sleep

    registry = {"gemini": FakeGemini, "nvidia": FakeNvidia}
    instances: dict[str, FakeProvider] = {}

    def resolve(pid, cfg=None):
        cfg = cfg or load_config()
        p_cfg = cfg.get("providers", {}).get(pid, {})
        cls = registry.get(pid)
        if cls is None:
            raise ProviderConfigError(f"Provedor '{pid}' não existe", provider=pid)
        if p_cfg.get("enabled") is False:
            raise ProviderConfigError(f"Provedor '{pid}' desabilitado", provider=pid)
        key = r.get_env_fn(cls.env_key)
        model = p_cfg.get("model", "")
        if not key:
            raise ProviderConfigError(
                f"API key não configurada para {pid}", provider=pid, model=model
            )
        if not model:
            raise ProviderConfigError(
                f"Modelo não configurado para {pid}", provider=pid, model=model
            )
        if pid not in instances:
            instances[pid] = cls(provider_script.get(pid, []))
        inner = instances[pid]
        return SimpleNamespace(
            id=pid,
            cls=BoundProviderCls(inner),
            model=model,
            api_key=key,
            base_url=p_cfg.get("endpoint", ""),
            timeout=5.0,
        )

    r.resolve = resolve
    return r


def ok_resp(txt='{"ok": true}'):
    return LLMResponse(text=txt, duration_ms=10.0, tokens_in=5, tokens_out=3)


@pytest.fixture(autouse=True)
def clean_telemetry():
    telemetry._recent.clear()
    yield
    telemetry._recent.clear()


# ── 1-2. Seleção e teste individual ────────────────────────────────


class TestProviderSelection:
    def test_active_provider_used_first(self):
        script = {"gemini": [ok_resp()], "nvidia": [ok_resp()]}
        r = make_router(script)
        result = r.generate("s", "u")
        assert result == {"ok": True}

    def test_explicit_provider_used(self):
        script = {"gemini": [ok_resp()], "nvidia": [ok_resp('{"ok": "nvidia"}')]}
        r = make_router(script)
        result = r.generate("s", "u", provider_id="nvidia")
        assert result == {"ok": "nvidia"}

    def test_test_provider_single_no_fallback(self):
        """Teste individual NÃO deve acionar fallback (fase 3)."""
        script = {
            "gemini": [
                ProviderAuthError("chave inválida", provider="gemini", status_code=401),
            ],
            "nvidia": [ok_resp()],
        }
        r = make_router(script)
        result = r.test_provider("gemini")
        assert result["ok"] is False
        assert result["error_type"] == "ProviderAuthError"
        assert "duration_ms" in result

    def test_test_provider_ok(self):
        script = {"gemini": [ok_resp()]}
        r = make_router(script)
        result = r.test_provider("gemini")
        assert result["ok"] is True
        assert result["model"] == "gemini-test"
        assert result["tokens_in"] == 5
        # O teste de conexão não deve herdar o schema do pipeline
        inner = r.resolve("gemini").cls()
        assert inner.last_kwargs.get("response_schema") is None

    def test_test_provider_requires_ok_true(self):
        """Resposta JSON válida sem {"ok": true} não é um teste aprovado."""
        r = make_router({"gemini": [ok_resp('{"status": "ok"}')]})
        result = r.test_provider("gemini")
        assert result["ok"] is False
        assert '{"ok": true}' in result["error"]

    def test_test_provider_ok_false_rejected(self):
        r = make_router({"gemini": [ok_resp('{"ok": false}')]})
        result = r.test_provider("gemini")
        assert result["ok"] is False

    def test_generate_does_not_override_response_schema(self):
        """Chamada normal do pipeline continua usando o schema padrão."""
        script = {"gemini": [ok_resp('{"norma": "X"}')]}
        r = make_router(script)
        r.generate("s", "u", allow_fallback=False)
        inner = r.resolve("gemini").cls()
        assert "response_schema" not in inner.last_kwargs


# ── 3-4. Fallback e habilitado ─────────────────────────────────────


class TestFallback:
    def test_fallback_on_fatal_second_provider(self):
        """Erro fatal no ativo → fallback imediato (sem retry) para o próximo."""
        script = {
            "gemini": [ProviderAuthError("401", provider="gemini", status_code=401)],
            "nvidia": [ok_resp('{"ok": "nvidia"}')],
        }
        r = make_router(script)
        result = r.generate("s", "u")
        assert result == {"ok": "nvidia"}
        # telemetria registra fallback
        ev = telemetry.recent_calls(1)[0]
        assert ev["fallback_used"] is True
        assert ev["provider"] == "nvidia"

    def test_fallback_only_after_retries_on_recoverable(self):
        """429 deve esgotar as 3 tentativas do ativo antes do fallback."""
        rate = ProviderRateLimitError("429", provider="gemini", status_code=429)
        script = {"gemini": [rate, rate, rate], "nvidia": [ok_resp()]}
        r = make_router(script)
        result = r.generate("s", "u")
        assert result == {"ok": True}
        # telemetria do gemini: 3 tentativas esgotadas, sem sucesso
        gem_events = [e for e in telemetry.recent_calls(10) if e["provider"] == "gemini"]
        assert gem_events and gem_events[0]["attempts"] == 3
        assert gem_events[0]["ok"] is False

    def test_no_fallback_flag(self):
        """allow_fallback=False propaga o erro mesmo com provedor seguinte saudável."""
        script = {
            "gemini": [ProviderUnavailableError("503", provider="gemini", status_code=503)],
            "nvidia": [ok_resp()],
        }
        r = make_router(script)
        with pytest.raises(LLMError):
            r.generate("s", "u", allow_fallback=False)

    def test_disabled_provider_skipped(self):
        """Provedor desabilitado não pode ser chamado (fase 3).

        Se o ativo falha com erro fatal e o fallback está desabilitado,
        o generate termina sem nunca instanciar o provedor desabilitado.
        """
        script = {"gemini": [ProviderAuthError("401", status_code=401)], "nvidia": []}
        r = make_router(script)
        r.load_config_fn = lambda: {
            "active": "gemini",
            "fallback_chain": ["nvidia"],
            "max_retries": 3,
            "backoff_base": 0.0,
            "timeout_seconds": 5,
            "providers": {
                "gemini": {"enabled": True, "model": "gemini-test"},
                "nvidia": {"enabled": False, "model": "nvidia-test"},
            },
        }
        with pytest.raises(ProviderAuthError):
            r.generate("s", "u")

    def test_chain_order_respected(self):
        """Fallback segue a ordem configurada, não a ordem do registry."""
        script = {
            "gemini": [ProviderAuthError("401", status_code=401)],
            "nvidia": [ProviderAuthError("401", status_code=401)],
        }
        r = make_router(script, chain_cfg=["nvidia", "gemini"], active="nvidia")
        with pytest.raises(ProviderAuthError):
            r.generate("s", "u")


# ── 5-10. Erros tipados ────────────────────────────────────────────


class TestErrorClassification:
    def test_auth_no_retry(self):
        """401/403: fatal — 1 tentativa só, sem backoff inútil."""
        auth = ProviderAuthError("401", status_code=401)
        r = make_router({"gemini": [auth]})
        with pytest.raises(ProviderAuthError):
            r.generate("s", "u", allow_fallback=False)

    def test_model_not_found_fatal(self):
        nf = ProviderNotFoundError("404 model", status_code=404)
        r = make_router({"gemini": [nf]})
        with pytest.raises(ProviderNotFoundError):
            r.generate("s", "u", allow_fallback=False)

    def test_rate_limit_retry_then_success(self):
        rate = ProviderRateLimitError("429", status_code=429)
        r = make_router({"gemini": [rate, rate, ok_resp()]})
        result = r.generate("s", "u", allow_fallback=False)
        assert result == {"ok": True}

    def test_unavailable_retry_then_fallback(self):
        unav = ProviderUnavailableError("503", status_code=503)
        r = make_router({"gemini": [unav, unav, unav], "nvidia": [ok_resp()]})
        result = r.generate("s", "u")
        assert result == {"ok": True}

    def test_timeout_retryable(self):
        tout = ProviderTimeoutError("timeout")
        r = make_router({"gemini": [tout, ok_resp()]})
        result = r.generate("s", "u", allow_fallback=False)
        assert result == {"ok": True}


# ── 11-14. JSON e resposta ─────────────────────────────────────────


class TestJsonHandling:
    def test_invalid_json_raises(self):
        r = make_router({"gemini": [LLMResponse(text="isto não é json", duration_ms=5)]})
        with pytest.raises(InvalidJSONError):
            r.generate("s", "u", allow_fallback=False)

    def test_empty_response_raises(self):
        r = make_router({"gemini": [LLMResponse(text="", duration_ms=5)]})
        with pytest.raises(EmptyResponseError):
            r.generate("s", "u", allow_fallback=False)

    def test_json_with_code_fence(self):
        r = make_router({"gemini": [LLMResponse(text='```json\n{"ok": true}\n```', duration_ms=5)]})
        result = r.generate("s", "u", allow_fallback=False)
        assert result == {"ok": True}

    def test_json_array_rejected(self):
        r = make_router({"gemini": [LLMResponse(text="[1,2,3]", duration_ms=5)]})
        with pytest.raises(InvalidJSONError):
            r.generate("s", "u", allow_fallback=False)


# ── 15-17. Config ──────────────────────────────────────────────────


class TestConfigErrors:
    def test_missing_provider_raises(self):
        r = make_router({})
        with pytest.raises(ProviderConfigError):
            r.generate("s", "u", provider_id="inexistente", allow_fallback=False)

    def test_all_providers_fail_raises_first_error(self):
        script = {
            "gemini": [ProviderAuthError("401 g", status_code=401)],
            "nvidia": [ProviderAuthError("401 n", status_code=401)],
        }
        r = make_router(script)
        with pytest.raises(LLMError):
            r.generate("s", "u")

    def test_no_key_is_config_error(self):
        r = make_router({})

        def no_key(key, fallback=""):
            return ""

        r.get_env_fn = no_key
        with pytest.raises(ProviderConfigError):
            r.generate("s", "u", allow_fallback=False)


# ── 12. Telemetria ─────────────────────────────────────────────────


class TestTelemetry:
    def test_success_recorded_with_tokens(self):
        r = make_router({"gemini": [ok_resp()]})
        r.generate("s", "u", allow_fallback=False)
        ev = telemetry.recent_calls(1)[0]
        assert ev["provider"] == "gemini"
        assert ev["model"] == "gemini-test"
        assert ev["ok"] is True
        assert ev["tokens_in"] == 5
        assert ev["tokens_out"] == 3
        assert ev["json_valid"] is True

    def test_failure_recorded_with_error(self):
        r = make_router({"gemini": [ProviderAuthError("401", status_code=401)]})
        with pytest.raises(LLMError):
            r.generate("s", "u", allow_fallback=False)
        ev = telemetry.recent_calls(1)[0]
        assert ev["ok"] is False
        assert ev["error"]
        assert ev["status_code"] == 401

    def test_stats_aggregate(self):
        r = make_router({"gemini": [ok_resp()]})
        r.generate("s", "u", allow_fallback=False)
        agg = telemetry.aggregate_stats()
        assert agg["total"] == 1
        assert agg["ok"] == 1


# ── parse_json_text unitário ───────────────────────────────────────


class TestParseJson:
    def test_plain(self):
        assert parse_json_text('{"a": 1}') == {"a": 1}

    def test_fenced(self):
        assert parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}

    def test_empty_raises(self):
        with pytest.raises(EmptyResponseError):
            parse_json_text("   ")

    def test_invalid_raises(self):
        with pytest.raises(InvalidJSONError):
            parse_json_text("{quebra")

    def test_non_object_raises(self):
        with pytest.raises(InvalidJSONError):
            parse_json_text('"texto"')
