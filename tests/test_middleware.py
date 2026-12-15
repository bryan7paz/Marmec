"""Tests for api/middleware.py — auth and rate limiter."""

from __future__ import annotations

import hashlib
import time
from unittest.mock import MagicMock, patch

import pytest
from api.middleware import (
    APIKeyAuth,
    RateLimiter,
    _hash_key,
    _load_api_keys,
)
from fastapi import HTTPException


class TestHashKey:
    def test_returns_sha256(self):
        result = _hash_key("test-key")
        expected = hashlib.sha256(b"test-key").hexdigest()
        assert result == expected

    def test_different_keys_different_hashes(self):
        assert _hash_key("key1") != _hash_key("key2")


class TestLoadApiKeys:
    @patch("api.middleware.load_env")
    def test_no_keys(self, mock_load):
        mock_load.return_value = {}
        assert _load_api_keys() == set()

    @patch("api.middleware.load_env")
    def test_single_key(self, mock_load):
        mock_load.return_value = {"API_KEY": "my-secret-key"}
        assert _load_api_keys() == {"my-secret-key"}

    @patch("api.middleware.load_env")
    def test_ignored_placeholder(self, mock_load):
        mock_load.return_value = {"API_KEY": "your_key_here"}
        assert _load_api_keys() == set()

    @patch("api.middleware.load_env")
    def test_multi_keys(self, mock_load):
        mock_load.return_value = {"API_KEYS": "key1,key2,key3"}
        assert _load_api_keys() == {"key1", "key2", "key3"}

    @patch("api.middleware.load_env")
    def test_multi_keys_with_spaces(self, mock_load):
        mock_load.return_value = {"API_KEYS": " key1 , key2 "}
        assert _load_api_keys() == {"key1", "key2"}

    @patch("api.middleware.load_env")
    def test_single_plus_multi(self, mock_load):
        mock_load.return_value = {"API_KEY": "single", "API_KEYS": "multi1,multi2"}
        result = _load_api_keys()
        assert result == {"single", "multi1", "multi2"}


class TestAPIKeyAuth:
    @staticmethod
    def _request(path="/protected", host="127.0.0.1", headers=None):
        from types import SimpleNamespace

        return SimpleNamespace(
            url=SimpleNamespace(path=path),
            client=SimpleNamespace(host=host),
            headers=headers or {},
        )

    @patch("api.middleware.load_env")
    def test_no_keys_allows_direct_local(self, mock_load):
        mock_load.return_value = {}
        auth = APIKeyAuth()
        import asyncio

        result = asyncio.run(auth(self._request(), api_key=None))
        assert result is None

    @patch("api.middleware.load_env")
    def test_no_keys_blocks_remote_client(self, mock_load):
        mock_load.return_value = {}
        auth = APIKeyAuth()
        import asyncio

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(auth(self._request(host="203.0.113.7"), api_key=None))
        assert exc_info.value.status_code == 503

    @patch("api.middleware.load_env")
    def test_no_keys_blocks_proxied_loopback(self, mock_load):
        """Nginx em localhost chega como 127.0.0.1 + X-Forwarded-For."""
        mock_load.return_value = {}
        auth = APIKeyAuth()
        request = self._request(headers={"x-forwarded-for": "203.0.113.7"})
        import asyncio

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(auth(request, api_key=None))
        assert exc_info.value.status_code == 503

    @patch("api.middleware.load_env")
    def test_no_keys_can_force_closed_locally(self, mock_load):
        mock_load.return_value = {"ALLOW_INSECURE_LOCAL": "0"}
        auth = APIKeyAuth()
        import asyncio

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(auth(self._request(), api_key=None))
        assert exc_info.value.status_code == 503

    @patch("api.middleware.load_env")
    def test_no_keys_blocks_production_even_locally(self, mock_load):
        mock_load.return_value = {"APP_ENV": "production"}
        auth = APIKeyAuth()
        import asyncio

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(auth(self._request(), api_key=None))
        assert exc_info.value.status_code == 503

    @patch("api.middleware.load_env")
    def test_public_path_skips_auth(self, mock_load):
        mock_load.return_value = {"API_KEY": "secret"}
        auth = APIKeyAuth()
        request = self._request(path="/health")

        import asyncio

        result = asyncio.run(auth(request, api_key=None))
        assert result is None

    @patch("api.middleware.load_env")
    def test_valid_key(self, mock_load):
        mock_load.return_value = {"API_KEY": "secret"}
        auth = APIKeyAuth()
        import asyncio

        result = asyncio.run(auth(self._request(), api_key="secret"))
        assert result == "secret"

    @patch("api.middleware.load_env")
    def test_invalid_key_raises_403(self, mock_load):
        mock_load.return_value = {"API_KEY": "secret"}
        auth = APIKeyAuth()
        import asyncio

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(auth(self._request(), api_key="wrong"))
        assert exc_info.value.status_code == 403

    @patch("api.middleware.load_env")
    def test_missing_key_raises_401(self, mock_load):
        mock_load.return_value = {"API_KEY": "secret"}
        auth = APIKeyAuth()
        import asyncio

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(auth(self._request(), api_key=None))
        assert exc_info.value.status_code == 401


class TestRateLimiter:
    def _make_request(self, client_host="127.0.0.1", forwarded=None):
        request = MagicMock()
        request.client.host = client_host
        request.headers = {}
        if forwarded:
            request.headers["x-forwarded-for"] = forwarded
        return request

    def test_allows_within_limit(self):
        limiter = RateLimiter(requests_per_minute=5, requests_per_hour=100)
        request = self._make_request()
        # Should not raise
        for _ in range(5):
            limiter.check(request)

    def test_exceeds_minute_limit(self):
        limiter = RateLimiter(requests_per_minute=3, requests_per_hour=1000)
        request = self._make_request()
        for _ in range(3):
            limiter.check(request)
        with pytest.raises(HTTPException) as exc_info:
            limiter.check(request)
        assert exc_info.value.status_code == 429

    def test_exceeds_hour_limit(self):
        limiter = RateLimiter(requests_per_minute=1000, requests_per_hour=2)
        request = self._make_request()
        for _ in range(2):
            limiter.check(request)
        with pytest.raises(HTTPException) as exc_info:
            limiter.check(request)
        assert exc_info.value.status_code == 429

    def test_different_clients_independent(self):
        limiter = RateLimiter(requests_per_minute=2, requests_per_hour=100)
        req1 = self._make_request(client_host="1.1.1.1")
        req2 = self._make_request(client_host="2.2.2.2")
        limiter.check(req1)
        limiter.check(req1)
        limiter.check(req2)  # Different client, should work
        with pytest.raises(HTTPException):
            limiter.check(req1)  # Same client, exceeded

    def test_forwarded_for_header(self):
        limiter = RateLimiter(requests_per_minute=1, requests_per_hour=100)
        req1 = self._make_request(forwarded="10.0.0.1, 10.0.0.2")
        req2 = self._make_request(forwarded="20.0.0.1")
        limiter.check(req1)
        with pytest.raises(HTTPException):
            limiter.check(req1)  # Same forwarded IP
        limiter.check(req2)  # Different forwarded IP

    def test_cleanup_removes_old_entries(self):
        limiter = RateLimiter(requests_per_minute=10, requests_per_hour=100)
        request = self._make_request()
        # Manually add old timestamps
        limiter._minute_windows["test"] = [time.time() - 120]  # 2 min ago
        limiter._hour_windows["test"] = [time.time() - 7200]  # 2 hours ago
        # Should not count old entries
        limiter.check(request)
        assert len(limiter._minute_windows["test"]) == 1

    def test_callable(self):
        limiter = RateLimiter(requests_per_minute=10, requests_per_hour=100)
        request = self._make_request()
        # __call__ delegates to check
        limiter(request)


class TestDependenteFantasma:
    """Regressão: Depends(instância) não pode gerar query param `request`.

    Com `from __future__ import annotations` no módulo do middleware, o FastAPI
    não resolve `Request` em instâncias (sem __globals__) e exigia um query
    param fantasma "request" → 422 em toda rota roteada (os testes de rota não
    pegavam porque sobrescrevem a dependência).
    """

    def test_api_key_auth_sem_query_params(self):
        from api.middleware import api_key_auth
        from fastapi.dependencies.utils import get_dependant

        dependant = get_dependant(path="/x", call=api_key_auth)
        assert [p.name for p in dependant.query_params] == []

    def test_rota_rounada_sem_override_retorna_200(self):
        from api.main import app
        from api.middleware import api_key_auth
        from fastapi.testclient import TestClient

        # Sem dependency_overrides — exatamente como em produção.
        # Força o estado "sem chave + local permitido" para o teste não
        # depender do config/secrets.env da máquina que roda a suíte.
        saved = (
            api_key_auth._keys,
            api_key_auth._key_hashes,
            api_key_auth._allow_insecure_local,
        )
        api_key_auth._keys = set()
        api_key_auth._key_hashes = set()
        api_key_auth._allow_insecure_local = True
        try:
            with TestClient(app, raise_server_exceptions=False) as c:
                resp = c.get("/regs/?page=1&size=5")
                assert resp.status_code == 200
                assert "items" in resp.json()
        finally:
            (
                api_key_auth._keys,
                api_key_auth._key_hashes,
                api_key_auth._allow_insecure_local,
            ) = saved


class TestForwardedForTrust:
    """X-Forwarded-For s? vale quando o peer ? um proxy confi?vel."""

    def _make_request(self, client_host, forwarded=None):
        request = MagicMock()
        request.client.host = client_host
        request.headers = {}
        if forwarded:
            request.headers["x-forwarded-for"] = forwarded
        return request

    def test_untrusted_peer_cannot_spoof_forwarded_for(self):
        limiter = RateLimiter(requests_per_minute=1, requests_per_hour=100)
        req_a = self._make_request("203.0.113.9", forwarded="1.1.1.1")
        req_b = self._make_request("203.0.113.9", forwarded="2.2.2.2")

        limiter.check(req_a)
        # Mesmo peer real: o XFF rotativo n?o pode criar clientes novos
        with pytest.raises(HTTPException):
            limiter.check(req_b)

    def test_trusted_proxy_uses_rightmost_untrusted_hop(self):
        limiter = RateLimiter(requests_per_minute=1, requests_per_hour=100)
        req_a = self._make_request("127.0.0.1", forwarded="9.9.9.9, 198.51.100.7")
        req_b = self._make_request("127.0.0.1", forwarded="7.7.7.7, 198.51.100.7")

        limiter.check(req_a)
        # Prefixo forjado muda, mas o IP real (?ltimo hop) ? o mesmo
        with pytest.raises(HTTPException):
            limiter.check(req_b)

    def test_reset_clears_windows(self):
        limiter = RateLimiter(requests_per_minute=1, requests_per_hour=100)
        req = self._make_request("127.0.0.1")
        limiter.check(req)
        with pytest.raises(HTTPException):
            limiter.check(req)
        limiter.reset()
        limiter.check(req)  # n?o levanta ap?s reset


class TestRateLimitMiddleware:
    def _app(self, rpm=1):
        from api.middleware import RateLimitMiddleware
        from fastapi import FastAPI

        app = FastAPI()
        app.add_middleware(RateLimitMiddleware, limiter=RateLimiter(rpm, 100))

        @app.get("/x")
        def x():
            return {"ok": True}

        @app.get("/static/app.js")
        def static_asset():
            return {"ok": True}

        return app

    def test_limits_registered_routes(self):
        from fastapi.testclient import TestClient

        with TestClient(self._app()) as client:
            assert client.get("/x").status_code == 200
            resp = client.get("/x")
            assert resp.status_code == 429
            assert "Rate limit" in resp.json()["detail"]
            assert "Retry-After" in resp.headers

    def test_static_assets_are_not_limited(self):
        from fastapi.testclient import TestClient

        with TestClient(self._app()) as client:
            for _ in range(3):
                assert client.get("/static/app.js").status_code == 200

    def test_app_registers_middleware_globally(self):
        from api.main import app
        from api.middleware import RateLimitMiddleware

        assert any(m.cls is RateLimitMiddleware for m in app.user_middleware)


class TestCORS:
    def test_default_is_local_only(self):
        from api.main import _cors_settings

        settings = _cors_settings({})
        assert settings["allow_origins"] == [
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]
        assert settings["allow_credentials"] is True

    def test_env_list(self):
        from api.main import _cors_settings

        settings = _cors_settings({"ALLOWED_ORIGINS": "https://a.example, https://b.example"})
        assert settings["allow_origins"] == ["https://a.example", "https://b.example"]

    def test_wildcard_disables_credentials(self):
        from api.main import _cors_settings

        settings = _cors_settings({"ALLOWED_ORIGINS": "*"})
        assert settings["allow_origins"] == ["*"]
        assert settings["allow_credentials"] is False


class TestAuthReload:
    """API_KEY salva em config/secrets.env passa a valer sem reiniciar."""

    @staticmethod
    def _request(path="/protected", host="127.0.0.1"):
        request = MagicMock()
        request.url.path = path
        request.client.host = host
        request.headers = {}
        return request

    @patch("api.middleware._env_signature", return_value=("", "", "", "", ""))
    @patch("api.middleware._secrets_signature")
    @patch("api.middleware._load_api_keys")
    def test_reloads_when_secrets_file_changes(self, mock_keys, mock_sig, _env):
        import asyncio

        mock_sig.return_value = (1, 10)
        mock_keys.return_value = {"old"}
        auth = APIKeyAuth()
        assert mock_keys.call_count == 1

        # Assinatura inalterada: usa cache, nao rel? o arquivo
        assert asyncio.run(auth(self._request(), api_key="old")) == "old"
        assert mock_keys.call_count == 1

        # POST /pipeline/settings gravou o arquivo -> assinatura muda
        mock_keys.return_value = {"new"}
        mock_sig.return_value = (2, 10)
        assert asyncio.run(auth(self._request(), api_key="new")) == "new"
        assert mock_keys.call_count == 2

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(auth(self._request(), api_key="old"))
        assert exc_info.value.status_code == 403

    @patch("api.middleware._env_signature")
    @patch("api.middleware._secrets_signature", return_value=None)
    @patch("api.middleware._load_api_keys")
    def test_reloads_when_env_changes(self, mock_keys, _sig, mock_env):
        import asyncio

        mock_env.return_value = ("", "", "", "", "")
        mock_keys.return_value = set()
        auth = APIKeyAuth()
        assert auth._keys == set()

        # API_KEY definida no ambiente em runtime
        mock_env.return_value = ("nova-chave", "", "", "", "")
        mock_keys.return_value = {"nova-chave"}
        assert asyncio.run(auth(self._request(), api_key="nova-chave")) == "nova-chave"


class TestTrustedProxyCIDR:
    """TRUSTED_PROXIES aceita IPs exatos, nomes e faixas CIDR."""

    @staticmethod
    def _request(client_host, forwarded=None):
        request = MagicMock()
        request.client.host = client_host
        request.headers = {}
        if forwarded:
            request.headers["x-forwarded-for"] = forwarded
        return request

    def test_cidr_marks_peer_as_trusted(self):
        limiter = RateLimiter(1, 100, trusted_proxies={"10.0.0.0/8"})
        req = self._request("10.1.2.3", "198.51.100.7")
        assert limiter._client_id(req) == "198.51.100.7"

    def test_skips_trusted_hops_from_the_right(self):
        limiter = RateLimiter(1, 100, trusted_proxies={"10.0.0.0/8"})
        req = self._request("10.0.0.5", "198.51.100.7, 10.9.9.9")
        assert limiter._client_id(req) == "198.51.100.7"

    def test_untrusted_peer_ignores_forwarded_header(self):
        limiter = RateLimiter(1, 100, trusted_proxies={"10.0.0.0/8"})
        req = self._request("203.0.113.9", "1.1.1.1")
        assert limiter._client_id(req) == "203.0.113.9"

    def test_hop_with_port_is_normalized(self):
        limiter = RateLimiter(1, 100, trusted_proxies={"10.0.0.0/8"})
        req = self._request("10.0.0.5", "198.51.100.7:5555")
        assert limiter._client_id(req) == "198.51.100.7"

    def test_ipv6_trusted_peer_and_bracket_hop(self):
        limiter = RateLimiter(1, 100, trusted_proxies={"::1", "2001:db8::/32"})
        req = self._request("2001:db8::5", "[203.0.113.7]:443")
        assert limiter._client_id(req) == "203.0.113.7"

    def test_spoofed_prefix_does_not_change_client(self):
        limiter = RateLimiter(1, 100, trusted_proxies={"10.0.0.0/8"})
        req_a = self._request("10.0.0.5", "9.9.9.9, 198.51.100.7")
        req_b = self._request("10.0.0.5", "7.7.7.7, 198.51.100.7")
        assert limiter._client_id(req_a) == limiter._client_id(req_b) == "198.51.100.7"
