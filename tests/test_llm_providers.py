"""Tests for core/llm_providers.py — multi-provider LLM gateway."""

from __future__ import annotations

from unittest.mock import patch

from core.llm_providers import (
    generate_structured,
    list_providers,
)


class TestListProviders:
    def test_returns_list(self):
        result = list_providers()
        assert isinstance(result, list)

    def test_each_entry_has_fields(self):
        result = list_providers()
        for p in result:
            assert "id" in p
            assert "name" in p
            assert "active" in p
            assert "configured" in p


class TestGenerateStructured:
    @patch("core.llm_providers._get_env")
    def test_raises_when_no_provider(self, mock_env):
        mock_env.return_value = ""
        try:
            generate_structured("sys", "usr")
            raise AssertionError("Should have raised")
        except Exception:
            pass


class TestGetEnv:
    def test_reads_os_environ_first(self, monkeypatch):
        monkeypatch.setenv("LLMP_TEST_KEY", "from-os")
        from core.llm_providers import _get_env

        assert _get_env("LLMP_TEST_KEY") == "from-os"

    def test_falls_back_to_secrets_env(self, monkeypatch, tmp_path):
        """Regressão: chaves em config/secrets.env devem ser vistas pelo provedor.

        Antes do fix _get_env lia só os.environ — segredos do dashboard
        nunca chegavam ao provedor (\"Nenhum provedor LLM disponível\").
        """
        monkeypatch.delenv("LLMP_TEST_KEY", raising=False)
        (tmp_path / "secrets.env").write_text("LLMP_TEST_KEY=from-file\n", encoding="utf-8")
        monkeypatch.setattr("core.config.CONFIG_DIR", tmp_path)

        from core.llm_providers import _get_env

        assert _get_env("LLMP_TEST_KEY") == "from-file"

    def test_missing_everywhere_returns_fallback(self, monkeypatch):
        monkeypatch.delenv("LLMP_TEST_KEY", raising=False)
        monkeypatch.setattr("core.config.CONFIG_DIR", __import__("pathlib").Path("/nonexistent"))
        from core.llm_providers import _get_env

        assert _get_env("LLMP_TEST_KEY", "dflt") == "dflt"


class TestGeminiResponseSchema:
    """O Gemini deve receber o schema do pipeline (campos + enums permitidos)."""

    def test_schema_is_pipeline_model(self):
        from core.llm.providers import structured_response_schema
        from processor.schema import RegulatoryAnalysis

        assert structured_response_schema() is RegulatoryAnalysis

    def test_schema_has_fields_and_allowed_values(self):
        from processor.schema import Aplicacao, Assunto, RegulatoryAnalysis, Status

        schema = RegulatoryAnalysis.model_json_schema()
        assert set(schema["properties"]) == set(RegulatoryAnalysis.model_fields)
        defs = schema["$defs"]
        assert defs["Assunto"]["enum"] == [e.value for e in Assunto]
        assert defs["Aplicacao"]["enum"] == [e.value for e in Aplicacao]
        assert defs["Status"]["enum"] == [e.value for e in Status]

    def test_invoke_passes_response_schema(self, monkeypatch):
        import sys
        import types

        from core.llm.providers import GeminiProvider
        from processor.schema import RegulatoryAnalysis

        captured: dict = {}

        class FakeConfig:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        class FakeHttpOptions:
            def __init__(self, **kwargs):
                pass

        class FakeResponse:
            text = '{"norma": "X"}'
            usage_metadata = None
            candidates = []

        class FakeModels:
            def generate_content(self, **kwargs):
                captured["_request"] = kwargs
                return FakeResponse()

        class FakeClient:
            def __init__(self, api_key=None, **kwargs):
                self.models = FakeModels()

        fake_genai = types.ModuleType("google.genai")
        fake_genai.types = types.SimpleNamespace(
            GenerateContentConfig=FakeConfig, HttpOptions=FakeHttpOptions
        )
        fake_genai.Client = FakeClient
        fake_google = types.ModuleType("google")
        fake_google.genai = fake_genai

        monkeypatch.setitem(sys.modules, "google", fake_google)
        monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

        resp = GeminiProvider().invoke("sys", "usr", "gemini-x", "key", "", 10)

        assert captured["response_schema"] is RegulatoryAnalysis
        assert captured["response_mime_type"] == "application/json"
        assert captured["_request"]["model"] == "gemini-x"
        assert resp.text == '{"norma": "X"}'

    def test_invoke_test_mode_without_response_schema(self, monkeypatch):
        """Teste de conexão: schema None (não força RegulatoryAnalysis)."""
        import sys
        import types

        from core.llm.providers import GeminiProvider

        captured: dict = {}

        class FakeConfig:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        class FakeHttpOptions:
            def __init__(self, **kwargs):
                pass

        class FakeResponse:
            text = '{"ok": true}'
            usage_metadata = None
            candidates = []

        class FakeModels:
            def generate_content(self, **kwargs):
                return FakeResponse()

        class FakeClient:
            def __init__(self, api_key=None, **kwargs):
                self.models = FakeModels()

        fake_genai = types.ModuleType("google.genai")
        fake_genai.types = types.SimpleNamespace(
            GenerateContentConfig=FakeConfig, HttpOptions=FakeHttpOptions
        )
        fake_genai.Client = FakeClient
        fake_google = types.ModuleType("google")
        fake_google.genai = fake_genai
        monkeypatch.setitem(sys.modules, "google", fake_google)
        monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

        resp = GeminiProvider().invoke(
            'Responda apenas com JSON válido: {"ok": true}',
            "teste de conexão",
            "gemini-x",
            "key",
            "",
            10,
            response_schema=None,
        )

        assert captured["response_schema"] is None
        assert captured["response_mime_type"] == "application/json"
        assert resp.text == '{"ok": true}'


class TestOpenAICompatContract:
    """OpenAI-compatível (NVIDIA etc.) recebe campos/valores do schema no prompt."""

    def _install_fake_openai(self, monkeypatch, captured):
        import sys
        import types

        class FakeAPIStatusError(Exception):
            status_code = 500

        class FakeCompletions:
            def create(self, **kwargs):
                captured.update(kwargs)
                choice = types.SimpleNamespace(
                    message=types.SimpleNamespace(content='{"ok": true}'),
                    finish_reason="stop",
                )
                return types.SimpleNamespace(choices=[choice], usage=None)

        class FakeOpenAI:
            def __init__(self, **kwargs):
                self.chat = types.SimpleNamespace(completions=FakeCompletions())

        fake = types.ModuleType("openai")
        fake.OpenAI = FakeOpenAI
        fake.APIStatusError = FakeAPIStatusError
        monkeypatch.setitem(sys.modules, "openai", fake)

    def test_contract_lists_all_fields_and_allowed_values(self):
        from core.llm.providers import structured_contract_text
        from processor.schema import Aplicacao, Assunto, RegulatoryAnalysis, Status

        text = structured_contract_text()
        for field_name in RegulatoryAnalysis.model_fields:
            assert f"- {field_name}:" in text
        for enum_cls in (Assunto, Aplicacao, Status):
            for value in enum_cls:
                assert str(value.value) in text

    def test_openai_compat_appends_contract_to_system_prompt(self, monkeypatch):
        from core.llm.providers import OpenAICompatProvider

        captured: dict = {}
        self._install_fake_openai(monkeypatch, captured)

        resp = OpenAICompatProvider().invoke(
            "SISTEMA", "USER", "modelo-x", "key", "https://api.example/v1", 10
        )

        system_msg = captured["messages"][0]
        assert system_msg["role"] == "system"
        assert system_msg["content"].startswith("SISTEMA")
        assert "Formato de saída obrigatório" in system_msg["content"]
        for field_name in ("norma", "assunto", "aplicacao", "status", "acao_sugerida"):
            assert f"- {field_name}:" in system_msg["content"]
        assert "SEG, INC, COM, NAV, CON, TRI, AMB, NAU, IMO" in system_msg["content"]
        assert "D, I, NP" in system_msg["content"]
        assert "R, N" in system_msg["content"]
        assert captured["response_format"] == {"type": "json_object"}
        assert resp.text == '{"ok": true}'

    def test_openai_compat_test_mode_skips_contract(self, monkeypatch):
        from core.llm.providers import NvidiaProvider

        captured: dict = {}
        self._install_fake_openai(monkeypatch, captured)

        NvidiaProvider().invoke(
            'Responda com {"ok": true}',
            "teste",
            "modelo-x",
            "key",
            "https://integrate.api.nvidia.com/v1",
            10,
            response_schema=None,
        )

        assert captured["messages"][0]["content"] == 'Responda com {"ok": true}'
