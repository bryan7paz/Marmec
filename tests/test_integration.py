"""Integration tests — end-to-end pipeline flow."""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure project root is on sys.path
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── Test data ────────────────────────────────────────────────────────

SAMPLE_LLM_RESPONSE = {
    "data_publicacao": "2024-06-15",
    "entrada_em_vigor": "2025-01-01",
    "requisito": "Certificação de equipamentos de segurança",
    "norma": "MSC.1/Circ.1234",
    "assunto": "SEG",
    "aplicacao": "D",
    "status": "R",
    "item": "1.2.3",
    "itens_modificados": "Anexo I, Seção 3",
    "acao_sugerida": "Atualizar equipamentos de salva-vida até 01/2025",
}


# ── 1. Spider registry ──────────────────────────────────────────────


class TestSpiderRegistry:
    def test_get_spider_returns_html_list(self):
        from crawler.spiders.registry import get_spider

        source = {"id": "test", "type": "html_list", "url": "https://example.com"}
        spider = get_spider(source)
        assert type(spider).__name__ == "HtmlListSpider"

    def test_get_spider_returns_login(self):
        from crawler.spiders.registry import get_spider

        source = {"id": "imodocs", "type": "login", "url": "https://docs.imo.org"}
        spider = get_spider(source)
        assert type(spider).__name__ == "ImodocsAdapter"

    def test_adapter_overrides_type(self):
        from crawler.spiders.registry import get_spider

        source = {"id": "imodocs", "type": "html_list", "url": "https://docs.imo.org"}
        spider = get_spider(source)
        assert type(spider).__name__ == "ImodocsAdapter"

    def test_imodocs_detected_by_pasted_url(self):
        from crawler.spiders.registry import get_spider

        # URL colada pelo usuário (id = domínio, sem auth block)
        source = {
            "id": "docs.imo.org",
            "type": "html_list",
            "url": "https://docs.imo.org/en/Search",
        }
        spider = get_spider(source)
        assert type(spider).__name__ == "ImodocsAdapter"

    def test_unknown_type_falls_back_to_html_list(self):
        from crawler.spiders.registry import get_spider

        source = {"id": "unknown", "type": "nonexistent", "url": "https://example.com"}
        spider = get_spider(source)
        assert type(spider).__name__ == "HtmlListSpider"


class TestImodocsSelectorCandidates:
    def test_defaults_when_not_configured(self):
        from crawler.spiders.adapters.imodocs import _selector_candidates

        assert _selector_candidates(None, ["#a", "#b"]) == ["#a", "#b"]
        assert _selector_candidates("  ", ["#a"]) == ["#a"]

    def test_configured_selector_comes_first_without_duplicates(self):
        from crawler.spiders.adapters.imodocs import _selector_candidates

        assert _selector_candidates("#custom", ["#a", "#custom", "#a"]) == [
            "#custom",
            "#a",
        ]


class TestImodocsLoginStatus:
    """Portal fora do ar não pode virar "campo de username não encontrado"."""

    class _Response:
        def __init__(self, status: int) -> None:
            self.status = status

    class _Page:
        def __init__(self, status: int) -> None:
            self._status = status
            self.url = "https://webaccounts.imo.org/Login.aspx?App=IMODOCS"

        async def goto(self, *args, **kwargs):
            return TestImodocsLoginStatus._Response(self._status)

    class _Browser:
        def __init__(self, page) -> None:
            self._page = page

        async def __aenter__(self):
            return self._page

        async def __aexit__(self, *exc):
            return False

    def _run(self, monkeypatch, page):
        import asyncio

        import core.browser
        import crawler.spiders.adapters.imodocs as imodocs

        monkeypatch.setattr(
            core.browser, "get_browser", lambda **kwargs: TestImodocsLoginStatus._Browser(page)
        )
        monkeypatch.setattr(
            imodocs,
            "load_env",
            lambda: {"IMODOCS_USER": "u", "IMODOCS_PASSWORD": "p"},
        )
        return asyncio.run(
            imodocs.ImodocsAdapter({"id": "imodocs", "url": "https://docs.imo.org"}).fetch_items()
        )

    def test_http_502_reports_portal_offline(self, monkeypatch):
        import pytest

        with pytest.raises(RuntimeError, match="HTTP 502"):
            self._run(monkeypatch, self._Page(502))


# ── 2. Storage ──────────────────────────────────────────────────────


class TestStorage:
    def test_enqueue_and_read(self, tmp_path, monkeypatch):
        import time

        from crawler import storage

        # Evita poluir data/queue.jsonl real com entradas de teste
        monkeypatch.setattr(storage, "DATA_DIR", tmp_path)

        item = {
            "title": f"Test Doc {time.time()}",
            "url": f"https://example.com/test_{int(time.time())}.pdf",
            "source_id": f"test_storage_{int(time.time())}",
        }
        content = f"test pdf content {time.time()}".encode()

        record = storage.enqueue(item, content)
        assert record is not None
        assert "local_path" in record

    def test_dedup_same_content(self, tmp_path, monkeypatch):
        from crawler import storage

        # Evita poluir data/queue.jsonl real com entradas de teste
        monkeypatch.setattr(storage, "DATA_DIR", tmp_path)

        item = {
            "title": "Test Dedup",
            "url": "https://example.com/dedup.pdf",
            "source_id": "test_dedup",
        }
        content = b"dedup content"

        r1 = storage.enqueue(item, content)
        r2 = storage.enqueue(item, content)
        assert r1 is not None
        assert r2 == {}  # skipped as duplicate

    def test_item_hash_is_stable(self):
        from crawler.storage import item_hash

        item = {"source_id": "a", "title": "Test", "url": "http://x.com"}
        h1 = item_hash(item)
        h2 = item_hash(item)
        assert h1 == h2
        assert len(h1) == 64  # SHA-256 hex


# ── 3. Text extraction ──────────────────────────────────────────────


class TestExtraction:
    def test_extract_html(self):
        from processor.extract import extract_text

        html = b"<html><body><h1>Regulation</h1><p>Text content</p></body></html>"
        text = extract_text(html, "html")
        assert "Regulation" in text
        assert "Text content" in text
        assert "<h1>" not in text  # tags removed


# ── 4. Normalizer ───────────────────────────────────────────────────


class TestNormalizer:
    def test_normalize_valid(self):
        from processor.normalizer import normalize

        result, issues = normalize(SAMPLE_LLM_RESPONSE)
        assert result.assunto == "SEG"
        assert result.aplicacao == "D"
        assert result.status == "R"
        assert issues == []

    def test_normalize_np_clears_action(self):
        from processor.normalizer import normalize

        data = {**SAMPLE_LLM_RESPONSE, "aplicacao": "NP"}
        result, issues = normalize(data)
        assert result.aplicacao == "NP"
        # Regra dura do prompt.yaml: NP implica acao_sugerida = null
        assert result.acao_sugerida is None
        assert issues == []


# ── 5. Prompt builder ───────────────────────────────────────────────


class TestPromptBuilder:
    def test_build_prompt_returns_tuple(self):
        from processor.prompt_builder import build_prompt

        system, user = build_prompt("test document text")
        assert isinstance(system, str)
        assert isinstance(user, str)
        assert len(system) > 100
        assert "test document text" in user


# ── 6. Pipeline state ───────────────────────────────────────────────


class TestPipelineState:
    def test_singleton(self):
        from core.pipeline_state import PipelineState

        s1 = PipelineState()
        s2 = PipelineState()
        assert s1 is s2

    def test_start_finish(self):
        from core.pipeline_state import PipelineState

        state = PipelineState()
        state.start()
        assert state.running is True

        state.finish(ok=True)
        assert state.running is False
        assert state.last_run_ok is True

    def test_snapshot(self):
        from core.pipeline_state import PipelineState

        state = PipelineState()
        snap = state.snapshot()
        assert "running" in snap
        assert "step" in snap
        assert "errors" in snap


# ── 7. LLM providers ────────────────────────────────────────────────


class TestLLMProviders:
    def test_list_providers(self):
        from core.llm_providers import list_providers

        providers = list_providers()
        assert isinstance(providers, list)
        assert len(providers) > 0

    def test_active_provider(self):
        from core.llm_providers import list_providers

        providers = list_providers()
        active = [p for p in providers if p.get("active")]
        assert len(active) == 1


# ── 8. Config ────────────────────────────────────────────────────────


class TestConfig:
    def test_load_llm_config(self):
        import yaml
        from core.config import CONFIG_DIR

        llm_path = CONFIG_DIR / "llm.yaml"
        assert llm_path.exists()
        with open(llm_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        assert "active" in cfg
        assert "providers" in cfg


class TestImodocsCaptcha:
    """Turnstile barra o login: mensagem precisa ser acionavel, nao "seletor"."""

    class _Page:
        url = "https://webaccounts.imo.org/Login.aspx?App=IMODOCS"
        html = (
            '<div id="turnstile-container">'
            '<input type="hidden" name="cf-turnstile-response" id="cf-chl-widget-abc_response">'
            "</div>"
        )

        async def goto(self, *args, **kwargs):
            return TestImodocsLoginStatus._Response(200)

        async def wait_for_selector(self, *args, **kwargs):
            return None

        async def fill(self, selector, value, timeout=None):
            if "Username" not in selector:
                raise RuntimeError("campo inexistente")

        async def click(self, *args, **kwargs):
            return None

        async def wait_for_load_state(self, *args, **kwargs):
            return None

        async def query_selector_all(self, *args, **kwargs):
            return []

        async def content(self):
            return self.html

        async def title(self):
            return "IMO Web Accounts"

    def test_marker_detection(self):
        from crawler.spiders.adapters.imodocs import _is_captcha_page

        assert _is_captcha_page('<input name="cf-turnstile-response">')
        assert _is_captcha_page('<div id="cf-chl-widget-x_response">')
        assert not _is_captcha_page("<html><body>login normal</body></html>")
        assert not _is_captcha_page("")

    def test_password_step_reports_captcha(self, monkeypatch):
        import asyncio

        import core.browser
        import crawler.spiders.adapters.imodocs as imodocs
        import pytest

        monkeypatch.setattr(
            core.browser,
            "get_browser",
            lambda **kwargs: TestImodocsLoginStatus._Browser(TestImodocsCaptcha._Page()),
        )
        monkeypatch.setattr(
            imodocs,
            "load_env",
            lambda: {"IMODOCS_USER": "u", "IMODOCS_PASSWORD": "p"},
        )

        with pytest.raises(RuntimeError, match="CAPTCHA"):
            asyncio.run(
                imodocs.ImodocsAdapter(
                    {"id": "imodocs", "url": "https://docs.imo.org"}
                ).fetch_items()
            )


class TestImodocsSession:
    """Sessão salva (cookies) evita o login com CAPTCHA."""

    def _adapter(self, state: str):
        from crawler.spiders.adapters.imodocs import ImodocsAdapter

        return ImodocsAdapter(
            {
                "id": "imodocs",
                "url": "https://docs.imo.org",
                "auth": {"storage_state": state},
            }
        )

    def test_storage_state_path_priority(self):
        from pathlib import Path

        from crawler.spiders.adapters.imodocs import (
            DEFAULT_STORAGE_STATE,
            _storage_state_path,
        )

        assert _storage_state_path({}, {}) == Path(DEFAULT_STORAGE_STATE)
        assert _storage_state_path({}, {"IMODOCS_STORAGE_STATE": "a.json"}) == Path("a.json")
        assert _storage_state_path(
            {"storage_state": "b.json"}, {"IMODOCS_STORAGE_STATE": "a.json"}
        ) == Path("b.json")

    def _patch(self, monkeypatch, tmp_path):
        import core.browser
        import crawler.spiders.adapters.imodocs as imodocs

        calls: dict = {}

        class _CM:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *exc):
                return False

        def fake_get_browser(storage_state=None):
            calls["storage_state"] = storage_state
            return _CM()

        monkeypatch.setattr(core.browser, "get_browser", fake_get_browser)
        monkeypatch.setattr(
            imodocs, "load_env", lambda: {"IMODOCS_USER": "u", "IMODOCS_PASSWORD": "p"}
        )

        async def no_login(self, *args, **kwargs):
            calls["login"] = True

        async def no_save(self, *args, **kwargs):
            calls["save"] = True

        monkeypatch.setattr(imodocs.ImodocsAdapter, "_login", no_login)
        monkeypatch.setattr(imodocs.ImodocsAdapter, "_save_state", no_save)
        return calls

    def test_saved_session_skips_login(self, monkeypatch, tmp_path):
        import asyncio

        import crawler.spiders.adapters.imodocs as imodocs

        state = tmp_path / "state.json"
        state.write_text("{}", encoding="utf-8")
        calls = self._patch(monkeypatch, tmp_path)

        async def alive(self, page):
            return True

        async def collect(self, page):
            return []

        monkeypatch.setattr(imodocs.ImodocsAdapter, "_session_alive", alive)
        monkeypatch.setattr(imodocs.ImodocsAdapter, "_collect", collect)

        assert asyncio.run(self._adapter(str(state)).fetch_items()) == []
        assert str(calls["storage_state"]) == str(state)
        assert "login" not in calls

    def test_expired_session_falls_back_to_login(self, monkeypatch, tmp_path):
        import asyncio

        import crawler.spiders.adapters.imodocs as imodocs

        state = tmp_path / "state.json"
        state.write_text("{}", encoding="utf-8")
        calls = self._patch(monkeypatch, tmp_path)

        async def dead(self, page):
            return False

        async def collect(self, page):
            calls["collect"] = True
            return []

        monkeypatch.setattr(imodocs.ImodocsAdapter, "_session_alive", dead)
        monkeypatch.setattr(imodocs.ImodocsAdapter, "_collect", collect)

        asyncio.run(self._adapter(str(state)).fetch_items())
        assert calls["login"] is True
        assert "collect" in calls

    def test_expired_session_login_error_propagates(self, monkeypatch, tmp_path):
        import asyncio

        import crawler.spiders.adapters.imodocs as imodocs
        import pytest

        state = tmp_path / "state.json"
        state.write_text("{}", encoding="utf-8")
        calls = self._patch(monkeypatch, tmp_path)

        async def dead(self, page):
            return False

        async def broken_login(self, *args, **kwargs):
            raise RuntimeError("CAPTCHA")

        monkeypatch.setattr(imodocs.ImodocsAdapter, "_session_alive", dead)
        monkeypatch.setattr(imodocs.ImodocsAdapter, "_login", broken_login)

        with pytest.raises(RuntimeError, match="CAPTCHA"):
            asyncio.run(self._adapter(str(state)).fetch_items())
        assert "collect" not in calls
