"""Sessões HTTP autenticadas compartilhadas entre spiders e downloader.

O adapter IMODOCS autentica no Playwright e exporta os cookies da sessão
(``context.storage_state()``). Este módulo mantém essas sessões apenas em
memória, indexadas por domínio, para que o downloader HTTPX envie os cookies
corretos — e somente para o domínio dono deles — sem gravar segredos em logs
ou em arquivos extras.

Regras de segurança:
  - cookies nunca aparecem em ``repr``/logs;
  - cada cookie só é enviado ao domínio/path para o qual foi emitido;
  - ``secure`` só vai em HTTPS;
  - cookies expirados são ignorados;
  - redirecionamento para outro domínio não recebe os cookies do domínio
    original (o downloader reavalia a sessão a cada salto);
  - headers customizados (ex.: Referer) são opcionais e nunca logados.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from core.config import logger

# Headers que nunca devem ser aceitos via configuração da fonte (controlados
# pelo cliente HTTP ou potencialmente perigosos).
_BLOCKED_HEADERS = {"cookie", "host", "content-length", "transfer-encoding", "connection"}

RefreshFn = Callable[[], Awaitable[Any]]


class AuthenticationRequiredError(RuntimeError):
    """Sessão ausente/expirada ou recurso exige autenticação (HTTP 401/403)."""


@dataclass
class Cookie:
    name: str
    value: str
    domain: str = ""
    path: str = "/"
    secure: bool = False
    expires: float | None = None

    def is_expired(self, now: float) -> bool:
        # Playwright usa -1 (ou 0) para cookie de sessão (sem expiração fixa)
        return self.expires is not None and self.expires > 0 and self.expires <= now

    def matches(self, host: str, path: str, is_https: bool) -> bool:
        if self.secure and not is_https:
            return False
        cookie_domain = (self.domain or "").lower().lstrip(".")
        host = host.lower()
        if cookie_domain:
            if self.domain.startswith("."):
                if host != cookie_domain and not host.endswith("." + cookie_domain):
                    return False
            elif host != cookie_domain:
                return False
        req_path = path or "/"
        cookie_path = self.path or "/"
        if cookie_path == "/":
            return True
        if req_path == cookie_path:
            return True
        if cookie_path.endswith("/"):
            return req_path.startswith(cookie_path)
        return req_path.startswith(cookie_path + "/")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Cookie | None:
        name = raw.get("name")
        value = raw.get("value")
        if not isinstance(name, str) or not name or value is None:
            return None
        expires_raw = raw.get("expires")
        try:
            expires = float(expires_raw) if expires_raw is not None else None
        except (TypeError, ValueError):
            expires = None
        return cls(
            name=name,
            value=str(value),
            domain=str(raw.get("domain") or ""),
            path=str(raw.get("path") or "/"),
            secure=bool(raw.get("secure", False)),
            expires=expires,
        )


@dataclass
class HttpSession:
    """Cookies + headers de uma sessão autenticada (valores nunca logados)."""

    domain: str
    cookies: list[Cookie] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    refresh: RefreshFn | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __repr__(self) -> str:
        return f"<HttpSession domain={self.domain!r} cookies={len(self.cookies)}>"

    __str__ = __repr__

    def update(self, cookies: list[dict[str, Any]] | None) -> None:
        parsed = []
        for raw in cookies or []:
            cookie = Cookie.from_dict(raw) if isinstance(raw, dict) else None
            if cookie is not None:
                parsed.append(cookie)
        with self._lock:
            self.cookies = parsed

    def has_valid_cookies(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            return any(not c.is_expired(now) for c in self.cookies)

    def cookie_header(self, url: str, now: float | None = None) -> str | None:
        """Monta o header ``Cookie`` aplicável à URL (ou None se nada vale)."""
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        is_https = parsed.scheme.lower() == "https"
        now = time.time() if now is None else now
        pairs: list[str] = []
        with self._lock:
            for cookie in self.cookies:
                if cookie.is_expired(now):
                    continue
                if cookie.matches(host, path, is_https):
                    pairs.append(f"{cookie.name}={cookie.value}")
        return "; ".join(pairs) if pairs else None

    def headers_for(self, url: str, now: float | None = None) -> dict[str, str]:
        """Headers da sessão aplicáveis à URL (inclui ``Cookie`` se houver).

        O retorno pode conter segredos; nunca deve ser logado/repr.
        """
        result = dict(self.headers)
        cookie = self.cookie_header(url, now=now)
        if cookie:
            result["Cookie"] = cookie
        return result

    async def refresh_cookies(self, now: float | None = None) -> bool:
        """Chama o callback de renovação e atualiza os cookies da sessão."""
        fn = self.refresh
        if fn is None:
            return self.has_valid_cookies(now)
        result = await fn()
        cookies = _normalize_cookies(result) if result is not None else None
        if cookies:
            self.update(cookies)
        return self.has_valid_cookies(now)


_sessions: dict[str, HttpSession] = {}
_sessions_lock = threading.Lock()


def _normalize_domain(domain_or_url: str) -> str:
    raw = (domain_or_url or "").strip().lower()
    if "://" in raw:
        raw = urlparse(raw).netloc or urlparse(raw).path
    raw = raw.split("/")[0].split(":")[0]
    return raw.lstrip(".")


def _sanitize_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    clean: dict[str, str] = {}
    for key, value in (headers or {}).items():
        name = str(key).strip()
        if not name or name.lower() in _BLOCKED_HEADERS:
            continue
        if "\r" in name or "\n" in name or "\r" in str(value) or "\n" in str(value):
            continue
        if not isinstance(value, (str, int, float)):
            continue
        clean[name] = str(value)
    return clean


def _normalize_cookies(cookies: Any) -> list[dict[str, Any]]:
    if isinstance(cookies, dict) and "cookies" in cookies:
        cookies = cookies.get("cookies", [])
    if not isinstance(cookies, list):
        return []
    return [c for c in cookies if isinstance(c, dict)]


def register_session(
    domain_or_url: str,
    cookies: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    headers: dict[str, Any] | None = None,
    refresh: RefreshFn | None = None,
) -> HttpSession | None:
    """Registra/atualiza a sessão de um domínio (sem logar cookies/headers)."""
    domain = _normalize_domain(domain_or_url)
    if not domain:
        return None
    raw_cookies = _normalize_cookies(cookies)
    headers_clean = _sanitize_headers(headers)
    with _sessions_lock:
        existing = _sessions.get(domain)
        if existing is not None:
            existing.update(raw_cookies)
            if headers is not None:
                existing.headers = headers_clean
            if refresh is not None:
                existing.refresh = refresh
            session = existing
        else:
            session = HttpSession(
                domain=domain,
                cookies=[c for c in (Cookie.from_dict(d) for d in raw_cookies) if c is not None],
                headers=headers_clean,
                refresh=refresh,
            )
            _sessions[domain] = session
    logger.info("Sessão HTTP registrada para %s (%d cookie(s) recebidos)", domain, len(raw_cookies))
    return session


def get_session(url_or_host: str) -> HttpSession | None:
    """Devolve a sessão cujo domínio cobre o host da URL (mais específico)."""
    raw = (url_or_host or "").strip().lower()
    if "://" in raw:
        host = (urlparse(raw).hostname or "").lower()
    else:
        host = raw.split("/")[0].split(":")[0]
    if not host:
        return None
    with _sessions_lock:
        matches = [
            (domain, session)
            for domain, session in _sessions.items()
            if host == domain or host.endswith("." + domain)
        ]
    if not matches:
        return None
    # domínio mais específico (mais longo) vence
    matches.sort(key=lambda item: len(item[0]), reverse=True)
    return matches[0][1]


def clear_sessions() -> None:
    """Limpa o registro em memória (usado em testes e shutdown)."""
    with _sessions_lock:
        _sessions.clear()
