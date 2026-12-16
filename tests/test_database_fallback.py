"""Testes da seleção de banco: fail-fast sem fallback silencioso."""

from __future__ import annotations

import pytest


class TestSqliteFallbackFlag:
    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_truthy_values(self, value):
        from api.database import _allow_sqlite_fallback

        assert _allow_sqlite_fallback({"ALLOW_SQLITE_FALLBACK": value}) is True

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "talvez"])
    def test_falsy_values(self, value):
        from api.database import _allow_sqlite_fallback

        assert _allow_sqlite_fallback({"ALLOW_SQLITE_FALLBACK": value}) is False


class TestResolveEngine:
    def test_without_database_url_uses_sqlite(self):
        from api.database import _resolve_engine

        assert _resolve_engine({}) is None
        assert _resolve_engine({"DATABASE_URL": "sqlite:///local.db"}) is None

    def test_postgres_available_returns_engine(self, monkeypatch):
        import api.database as db

        sentinel = object()
        monkeypatch.setattr(db, "_connect_postgres", lambda url: sentinel)
        engine = db._resolve_engine({"DATABASE_URL": "postgresql+psycopg2://u:p@localhost/db"})
        assert engine is sentinel

    def test_postgres_unavailable_fails_fast_by_default(self, monkeypatch):
        import api.database as db

        def boom(url):
            raise OSError("connection refused")

        monkeypatch.setattr(db, "_connect_postgres", boom)
        with pytest.raises(RuntimeError, match="PostgreSQL indisponível"):
            db._resolve_engine({"DATABASE_URL": "postgresql+psycopg2://u:p@localhost/db"})

    def test_postgres_unavailable_falls_back_only_when_explicit(self, monkeypatch):
        import api.database as db

        def boom(url):
            raise OSError("connection refused")

        monkeypatch.setattr(db, "_connect_postgres", boom)
        env = {
            "DATABASE_URL": "postgresql+psycopg2://u:p@localhost/db",
            "ALLOW_SQLITE_FALLBACK": "true",
        }
        assert db._resolve_engine(env) is None
