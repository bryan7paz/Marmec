"""Shared test fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure project root is on sys.path for imports
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """Evita que testes acumulem janelas do limiter global (60 req/min)."""
    from api.middleware import rate_limiter

    rate_limiter.reset()
    yield
    rate_limiter.reset()
