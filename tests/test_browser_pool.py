"""Browser pool — reuso do Chromium e fechamento por inatividade (RAM leve)."""

from __future__ import annotations

import asyncio

import pytest
from core import browser
from playwright.async_api import Error as PlaywrightError


def test_browser_idle_close(monkeypatch):
    """Sem uso por BROWSER_IDLE_TIMEOUT o Chromium fecha sozinho; reabre no proximo uso."""
    monkeypatch.setenv("BROWSER_IDLE_TIMEOUT", "0.4")

    async def scenario():
        try:
            async with browser.get_browser() as page:
                assert page is not None
        except PlaywrightError as exc:
            if "doesn't exist" in str(exc) or "playwright install" in str(exc):
                await browser._shutdown()
                return "skip"
            raise
        await asyncio.sleep(1.0)
        assert browser._browser is None, "browser deveria ter fechado por inatividade"

        # reabre no proximo uso
        async with browser.get_browser() as page2:
            assert page2 is not None
        await browser.close_pool()
        return "ok"

    resultado = asyncio.run(scenario())
    if resultado == "skip":
        pytest.skip("navegadores Playwright nao instalados (playwright install chromium)")


class _FakePage:
    def __init__(self) -> None:
        self.routes = 0

    async def route(self, *args, **kwargs):
        self.routes += 1

    async def close(self):
        return None


class _FakeContext:
    def __init__(self) -> None:
        self.page = _FakePage()
        self.closed = False

    async def new_page(self):
        return self.page

    async def close(self):
        self.closed = True


class _FakeBrowser:
    def __init__(self) -> None:
        self.context: _FakeContext | None = None
        self.context_kwargs: dict = {}
        self.page_calls = 0

    def is_connected(self) -> bool:
        return True

    async def new_context(self, **kwargs):
        self.context_kwargs = kwargs
        self.context = _FakeContext()
        return self.context

    async def new_page(self):
        self.page_calls += 1
        return _FakePage()


def test_storage_state_creates_authenticated_context(monkeypatch):
    """Sessão salva vira um contexto com cookies (IMODOCS)."""
    monkeypatch.setenv("BROWSER_IDLE_TIMEOUT", "0")
    fake = _FakeBrowser()
    monkeypatch.setattr(browser, "_pw", object())
    monkeypatch.setattr(browser, "_browser", fake)

    async def scenario():
        async with browser.get_browser(storage_state="data/state.json") as page:
            assert page is not None
        return fake

    fake = asyncio.run(scenario())

    assert fake.context_kwargs == {"storage_state": "data/state.json"}
    assert fake.context is not None and fake.context.closed is True
    assert fake.page_calls == 0  # não criou página avulsa


def test_without_storage_state_keeps_plain_page(monkeypatch):
    """Sem sessão salva, o comportamento antigo (página avulsa) continua."""
    monkeypatch.setenv("BROWSER_IDLE_TIMEOUT", "0")
    fake = _FakeBrowser()
    monkeypatch.setattr(browser, "_pw", object())
    monkeypatch.setattr(browser, "_browser", fake)

    async def scenario():
        async with browser.get_browser() as page:
            assert page is not None

    asyncio.run(scenario())

    assert fake.context_kwargs == {}
    assert fake.page_calls == 1
