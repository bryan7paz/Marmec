"""Bloqueio de URLs não públicas (proteção contra SSRF).

Regra: apenas ``http``/``https`` para hosts cujo DNS resolva exclusivamente
para IPs públicos. IPs privados, loopback, link-local (inclui metadados de
nuvem 169.254.169.254), reservados, CGNAT e multicast são recusados. O mesmo
guard é reaplicado a cada salto de redirecionamento.

Limitação conhecida: a validação resolve o DNS e a conexão resolve de novo
(TOCTOU). Um atacante com controle de DNS ainda pode tentar *DNS rebinding*
entre a checagem e a conexão; para mitigar de vez seria preciso fixar o IP
resolvido na conexão. O guard elimina o caso comum (URL apontando direto
para a rede interna) e reduz bastante a superfície.
"""

from __future__ import annotations

import ipaddress
import socket
from functools import lru_cache
from urllib.parse import urlparse

from core.config import load_env, logger

ALLOWED_SCHEMES = {"http", "https"}

# Esquemas que o navegador usa internamente e que não abrem conexão TCP.
_BROWSER_INTERNAL_SCHEMES = {"about", "blob", "data"}


class UnsafeURLError(ValueError):
    """URL bloqueada pelo guard de SSRF."""


@lru_cache(maxsize=1)
def _private_network_allowed() -> bool:
    """Opt-in EXPLÍCITO para desenvolvimento (crawlear localhost/rede interna).

    Lido uma única vez por processo: o guard do browser é chamado em cada
    sub-recurso da página, então reler ``secrets.env`` a cada requisição
    sairia caro. Alterar o valor exige reiniciar a aplicação.
    """
    raw = load_env().get("ALLOW_PRIVATE_NETWORK", "")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _is_public_ip(value: str) -> bool:
    """True apenas para IP global (nem privado, nem loopback/link-local/etc.)."""
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    return bool(ip.is_global and not ip.is_multicast)


def resolve_host(host: str, port: int | None = None) -> list[str]:
    """Resolve todas as famílias do host ou levanta ``UnsafeURLError``."""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise UnsafeURLError(f"host não resolvido: {host}") from exc

    addresses = sorted({info[4][0] for info in infos})
    if not addresses:
        raise UnsafeURLError(f"host sem endereço: {host}")
    return addresses


def validate_public_url(url: str) -> str:
    """Valida esquema/host e retorna a URL.

    Levanta ``UnsafeURLError`` quando a URL não é http(s) ou quando qualquer
    endereço resolvido para o host não é público.
    """
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURLError("esquema não permitido (use http:// ou https://)")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL sem host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURLError("porta inválida na URL") from exc

    if _private_network_allowed():
        return parsed.geturl()

    for address in resolve_host(host, port):
        if not _is_public_ip(address):
            raise UnsafeURLError(f"destino não público bloqueado: {host} -> {address}")
    return parsed.geturl()


def is_allowed_browser_url(url: str) -> bool:
    """Decide se o navegador pode carregar a URL (navegação ou sub-recurso)."""
    scheme = urlparse(url).scheme.lower()
    if scheme in _BROWSER_INTERNAL_SCHEMES:
        return True
    try:
        validate_public_url(url)
    except UnsafeURLError as exc:
        logger.warning("URL bloqueada no navegador: %s (%s)", url[:200], exc)
        return False
    return True
