"""Database session configuration — PostgreSQL with explicit SQLite local mode.

Se ``DATABASE_URL`` aponta para PostgreSQL e a conexão falha, a aplicação
falha rápido em vez de trocar silenciosamente de banco. O fallback para
SQLite local só acontece quando não há PostgreSQL configurado ou quando
``ALLOW_SQLITE_FALLBACK=true`` é definido explicitamente.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path

from core.config import load_env, logger
from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker


def _sqlite_unaccent(value: str | None) -> str | None:
    """SQL function: strip accents (SQLite has no native unaccent)."""
    if value is None:
        return None
    return unicodedata.normalize("NFD", value).encode("ascii", "ignore").decode("ascii")


def _allow_sqlite_fallback(env: dict[str, str]) -> bool:
    raw = env.get("ALLOW_SQLITE_FALLBACK", "")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _connect_postgres(url: str):
    """Testa a conexão e devolve o engine PostgreSQL; levanta exceção em falha."""
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 3})
    try:
        with engine.connect() as conn:
            conn.close()
    except Exception:
        engine.dispose()
        raise
    return engine


def _resolve_engine(env: dict[str, str]):
    """Retorna o engine PostgreSQL ou ``None`` (modo SQLite local)."""
    url = env.get("DATABASE_URL", "")
    if not url or "sqlite" in url:
        return None
    try:
        return _connect_postgres(url)
    except Exception as exc:
        if not _allow_sqlite_fallback(env):
            raise RuntimeError(
                "PostgreSQL indisponível em DATABASE_URL. Corrija a conexão ou "
                "defina ALLOW_SQLITE_FALLBACK=true (apenas desenvolvimento)."
            ) from exc
        logger.warning(
            "PostgreSQL indisponível — usando SQLite local (ALLOW_SQLITE_FALLBACK=true): %s",
            exc,
        )
        return None


env = load_env()
engine = _resolve_engine(env)
_is_sqlite = engine is None

if _is_sqlite:
    _db_path = Path(__file__).resolve().parent.parent / "data" / "regulatory.db"
    _db_path.parent.mkdir(parents=True, exist_ok=True)
    DATABASE_URL = f"sqlite:///{_db_path}"
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

    # Enable WAL mode for better concurrency
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()
        dbapi_conn.create_function("unaccent", 1, _sqlite_unaccent)
else:
    DATABASE_URL = env.get("DATABASE_URL", "")
    logger.info("Conectado ao PostgreSQL")


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
