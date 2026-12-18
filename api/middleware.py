"""API key authentication and rate limiting middleware."""

# NOTA: este módulo NÃO usa `from __future__ import annotations`.
# As dependências aqui são instâncias (APIKeyAuth/RateLimiter) usadas via
# Depends()/add_api_route; com anotações postergadas o FastAPI não resolve
# `Request` (sem __globals__ na instância) e exige um query param fantasma
# "request" → 422 em todas as rotas roteadas.

import hashlib
import ipaddress
import os
import time
from collections import defaultdict

from core.config import CONFIG_DIR, load_env, logger
from fastapi import HTTPException, Request, Security
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader

# ── API Key Auth ─────────────────────────────────────────────────────

API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)

# Public endpoints that don't require authentication
PUBLIC_PATHS = {
    "/",
    "/old",
    "/health",
    "/docs",
    "/openapi.json",
    "/redoc",
}

# Hosts considerados locais quando NENHUMA chave está configurada.
# "testclient" é o peer do Starlette TestClient (in-process, não vem da rede).
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}

# Cabeçalhos que indicam tráfego vindo de um proxy reverso. Se estiverem
# presentes, o peer loopback é o proxy — não o usuário final.
_FORWARDING_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")


def _env_flag(env: dict[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off", ""}


def _insecure_local_allowed(env: dict[str, str]) -> bool:
    """Sem chave, permite apenas acesso local direto (nunca via proxy/produção)."""
    if not _env_flag(env, "ALLOW_INSECURE_LOCAL", True):
        return False
    app_env = (env.get("APP_ENV") or env.get("ENVIRONMENT") or "").strip().lower()
    return app_env not in {"prod", "production"}


def _is_direct_local_request(request) -> bool:
    host = request.client.host if request.client else ""
    if host not in _LOCAL_HOSTS:
        return False
    headers = request.headers
    return not any(headers.get(h) for h in _FORWARDING_HEADERS)


def _load_api_keys() -> set[str]:
    """Load allowed API keys from environment."""
    env = load_env()
    keys = set()

    # Single key mode
    single = env.get("API_KEY", "")
    if single and not single.startswith("your_"):
        keys.add(single)

    # Multi-key mode (comma-separated)
    multi = env.get("API_KEYS", "")
    if multi:
        for k in multi.split(","):
            k = k.strip()
            if k and not k.startswith("your_"):
                keys.add(k)

    return keys


def _hash_key(key: str) -> str:
    """Hash an API key for safe comparison."""
    return hashlib.sha256(key.encode()).hexdigest()


# Arquivo e variáveis que influenciam a autenticação. Se mudarem em disco
# (ex.: POST /pipeline/settings gravando API_KEY), a próxima requisição
# recarrega as chaves sem precisar reiniciar o serviço.
_SECRETS_ENV = CONFIG_DIR / "secrets.env"
_AUTH_ENV_VARS = (
    "API_KEY",
    "API_KEYS",
    "APP_ENV",
    "ENVIRONMENT",
    "ALLOW_INSECURE_LOCAL",
)


def _secrets_signature() -> tuple[int, int] | None:
    try:
        stat = _SECRETS_ENV.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _env_signature() -> tuple[str, ...]:
    return tuple(os.environ.get(name, "") for name in _AUTH_ENV_VARS)


class APIKeyAuth:
    """FastAPI dependency for API key authentication."""

    def __init__(self):
        self._keys: set[str] = set()
        self._key_hashes: set[str] = set()
        self._allow_insecure_local = False
        self._signature: tuple | None = None
        self._load()

    def _load(self) -> None:
        # Lê e só fixa a assinatura se o arquivo/ambiente não mudaram durante a
        # leitura — evita cachear um secrets.env parcialmente gravado.
        for _ in range(3):
            before = (_secrets_signature(), _env_signature())
            keys = _load_api_keys()
            after = (_secrets_signature(), _env_signature())
            if before == after:
                break

        self._keys = keys
        self._key_hashes = {_hash_key(k) for k in self._keys}
        self._allow_insecure_local = _insecure_local_allowed(load_env())
        self._signature = after
        if self._keys:
            logger.info("API Key auth: %d chave(s) configurada(s)", len(self._keys))
        elif self._allow_insecure_local:
            logger.warning(
                "API Key auth: NENHUMA chave configurada — apenas acesso local direto "
                "(configure API_KEY/API_KEYS para expor a API)"
            )
        else:
            logger.warning(
                "API Key auth: NENHUMA chave configurada e ALLOW_INSECURE_LOCAL desativado "
                "— API bloqueada (fail-closed)"
            )

    def _refresh_if_changed(self) -> None:
        signature = (_secrets_signature(), _env_signature())
        if signature != self._signature:
            logger.info("Configuração de API key alterada — recarregando autenticação")
            self._load()

    async def __call__(
        self,
        request: Request,
        api_key: str | None = Security(API_KEY_HEADER),
    ) -> str | None:
        # Skip auth for public paths
        path = request.url.path
        if path in PUBLIC_PATHS:
            return None

        self._refresh_if_changed()

        # Sem chave configurada: fail-closed, exceto acesso local direto.
        if not self._keys:
            if self._allow_insecure_local and _is_direct_local_request(request):
                return None
            raise HTTPException(
                status_code=503,
                detail=(
                    "API key não configurada. Defina API_KEY ou API_KEYS em config/secrets.env "
                    "para expor a API."
                ),
            )

        # Validate key
        if not api_key:
            raise HTTPException(
                status_code=401,
                detail="API key required. Pass X-API-Key header.",
                headers={"WWW-Authenticate": "ApiKey"},
            )

        key_hash = _hash_key(api_key)
        if key_hash not in self._key_hashes:
            raise HTTPException(
                status_code=403,
                detail="Invalid API key",
            )

        return api_key


# Singleton dependency
api_key_auth = APIKeyAuth()


# ── Rate Limiter ─────────────────────────────────────────────────────


def _host_only(value: str) -> str:
    """Normaliza um hop: remove porta, colchetes de IPv6 e espaços."""
    host = (value or "").strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    if host.count(":") == 1:
        return host.rsplit(":", 1)[0]
    return host


class RateLimiter:
    """Simple in-memory rate limiter using sliding window."""

    def __init__(
        self,
        requests_per_minute: int | None = None,
        requests_per_hour: int | None = None,
        trusted_proxies: set[str] | None = None,
    ):
        # Allow override via env vars (useful for tests)
        import os

        self.rpm = requests_per_minute or int(os.getenv("RATE_LIMIT_RPM", "60"))
        self.rph = requests_per_hour or int(os.getenv("RATE_LIMIT_RPH", "1000"))
        self._minute_windows: dict[str, list[float]] = defaultdict(list)
        self._hour_windows: dict[str, list[float]] = defaultdict(list)
        if trusted_proxies is None:
            raw = load_env().get("TRUSTED_PROXIES", "127.0.0.1,::1,testclient")
            entries = {p.strip() for p in raw.split(",") if p.strip()}
        else:
            entries = set(trusted_proxies)
        self.trusted_proxies = entries
        self._trusted_names: set[str] = set()
        self._trusted_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for entry in entries:
            try:
                self._trusted_networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                self._trusted_names.add(_host_only(entry))

    def _is_trusted(self, host: str) -> bool:
        """True para nome listado ou IP dentro de uma faixa CIDR confiável."""
        candidate = _host_only(host)
        if not candidate:
            return False
        if candidate in self._trusted_names:
            return True
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            return False
        return any(ip in network for network in self._trusted_networks)

    def _client_id(self, request: Request) -> str:
        """Get client identifier (IP or API key).

        ``X-Forwarded-For`` só é considerado quando o peer é um proxy
        confiável (IP exato ou faixa CIDR em ``TRUSTED_PROXIES``).
        Percorremos a lista da direita para a esquerda (o último valor é o
        que o proxy confiável acrescentou), ignorando hops também confiáveis.
        Assim um cliente não consegue burlar o limite enviando seu próprio
        ``X-Forwarded-For``.
        """
        peer = request.client.host if request.client else "unknown"
        forwarded = request.headers.get("x-forwarded-for") if request.headers else None
        if forwarded and self._is_trusted(peer):
            hops = [h.strip() for h in forwarded.split(",") if h.strip()]
            for hop in reversed(hops):
                if not self._is_trusted(hop):
                    return _host_only(hop)
        return _host_only(peer)

    def reset(self) -> None:
        """Limpa as janelas (usado entre testes e em manutenção)."""
        self._minute_windows.clear()
        self._hour_windows.clear()

    def _cleanup(self, window: list[float], window_seconds: float) -> list[float]:
        """Remove old entries from a window."""
        cutoff = time.time() - window_seconds
        return [t for t in window if t > cutoff]

    def check(self, request: Request) -> None:
        """Check rate limit. Raises 429 if exceeded."""
        # Allow disabling rate limiting via env var (for tests)
        import os

        if os.getenv("RATE_LIMIT_DISABLED", "").lower() in {"1", "true", "yes"}:
            return

        client = self._client_id(request)
        now = time.time()

        # Check per-minute limit
        self._minute_windows[client] = self._cleanup(self._minute_windows[client], 60)
        if len(self._minute_windows[client]) >= self.rpm:
            retry_after = int(self._minute_windows[client][0] + 60 - now) + 1
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded: {self.rpm} req/min",
                headers={"Retry-After": str(retry_after)},
            )

        # Check per-hour limit
        self._hour_windows[client] = self._cleanup(self._hour_windows[client], 3600)
        if len(self._hour_windows[client]) >= self.rph:
            retry_after = int(self._hour_windows[client][0] + 3600 - now) + 1
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded: {self.rph} req/hour",
                headers={"Retry-After": str(retry_after)},
            )

        # Record this request
        self._minute_windows[client].append(now)
        self._hour_windows[client].append(now)

    def __call__(self, request: Request) -> None:
        self.check(request)


# Singleton dependency
rate_limiter = RateLimiter()


class RateLimitMiddleware:
    """Aplica o rate limiter global a todas as requisições HTTP.

    Fica em middleware (e não em uma rota específica) para cobrir de fato
    todas as rotas registradas — inclusive as criadas depois. Assets
    estáticos ficam de fora.
    """

    def __init__(self, app, limiter=None):
        self.app = app
        self.limiter = limiter or rate_limiter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path.startswith("/static/"):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        try:
            self.limiter.check(request)
        except HTTPException as exc:
            response = JSONResponse(
                {"detail": exc.detail},
                status_code=exc.status_code,
                headers=exc.headers,
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
