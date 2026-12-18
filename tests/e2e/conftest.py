"""Shared E2E test fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure project root is on sys.path
ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_configure(config):
    """Also check at configure time for marker-only runs."""
    markexpr = getattr(config.option, "markexpr", "") or ""
    if "e2e" in markexpr and "not e2e" not in markexpr:
        import os

        os.environ["RATE_LIMIT_DISABLED"] = "true"


def pytest_collection_modifyitems(config, items):
    """Disable rate limiting when e2e tests are collected (by path or marker)."""
    # Check if any test is in e2e directory or has e2e marker
    e2e_by_path = any("e2e" in str(item.fspath) for item in items)

    markexpr = getattr(config.option, "markexpr", "") or ""
    e2e_by_marker = "e2e" in markexpr and "not e2e" not in markexpr

    if e2e_by_path or e2e_by_marker:
        import os

        os.environ["RATE_LIMIT_DISABLED"] = "true"


@pytest.fixture(scope="session")
def base_url():
    """Base URL for the running app."""
    import os

    return os.getenv("BASE_URL", "http://127.0.0.1:8000")


@pytest.fixture(scope="session")
def api_url(base_url):
    """API base URL."""
    return f"{base_url}"


@pytest.fixture(scope="session")
def page_context():
    """Playwright browser context for E2E tests."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1920, "height": 1080},
                locale="pt-BR",
            )
            yield context
            context.close()
            browser.close()
    except ImportError:
        pytest.skip("playwright não instalado")
