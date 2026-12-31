"""SSRF protection for outbound connections to remote MCP servers.

Two layers:

1. ``validate_remote_url`` runs when a server is registered or updated, to give
   the administrator an immediate, clear error.
2. ``GuardedNetworkBackend`` runs at every TCP connect the HTTP client makes. It
   resolves the hostname itself, rejects non-public addresses, and connects to
   the address it validated. Because the check and the connect use the same
   resolution, DNS rebinding (public address at registration, private address at
   connect) cannot get past it, and neither can a redirect to an internal host.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpcore2
import httpx2

from app.core.errors import ValidationFailed

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class SsrfBlocked(ValidationFailed):
    code = "ssrf_blocked"


def is_public_address(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # is_global excludes loopback, private, link-local (incl. cloud metadata
    # 169.254.169.254), carrier-grade NAT, reserved and unspecified. It does
    # not exclude every multicast range, so that is checked separately.
    return ip.is_global and not ip.is_multicast


async def resolve_public_addresses(host: str, port: int, *, allow_private: bool) -> list[str]:
    """Resolve ``host`` and return its addresses, refusing any non-public one."""
    try:
        literal: IPAddress | None = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None

    if literal is not None:
        addresses: list[IPAddress] = [literal]
    else:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise SsrfBlocked(f"Cannot resolve host {host!r}") from exc
        addresses = list(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in infos))

    if not addresses:
        raise SsrfBlocked(f"Host {host!r} did not resolve to any address")
    if not allow_private:
        # Any private answer poisons the whole name: a split-horizon record must
        # not be usable to reach inside.
        blocked = [str(a) for a in addresses if not is_public_address(a)]
        if blocked:
            raise SsrfBlocked(
                f"Host {host!r} resolves to a non-public address ({blocked[0]}); "
                "connections to loopback, private and link-local networks are not allowed"
            )
    return [str(a) for a in addresses]


def validate_remote_url(url: str, *, require_https: bool) -> str:
    """Syntactic checks on a remote MCP URL. Returns the normalised URL."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValidationFailed("URL is not valid") from exc
    if parts.scheme not in ("http", "https"):
        raise ValidationFailed("URL scheme must be http or https")
    if require_https and parts.scheme != "https":
        raise ValidationFailed("URL must use https")
    if not parts.hostname:
        raise ValidationFailed("URL must include a host")
    if parts.username or parts.password:
        # Credentials belong in the encrypted auth configuration, not the URL.
        raise ValidationFailed("URL must not contain credentials")
    if parts.fragment:
        raise ValidationFailed("URL must not contain a fragment")
    if port is not None and not 0 < port < 65536:
        raise ValidationFailed("URL port is out of range")
    return parts.geturl()


class GuardedNetworkBackend(httpcore2.AsyncNetworkBackend):
    def __init__(self, *, allow_private: bool) -> None:
        self._inner = httpcore2.AnyIOBackend()
        self._allow_private = allow_private

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        addresses = await resolve_public_addresses(host, port, allow_private=self._allow_private)
        last_error: Exception | None = None
        for address in addresses:
            try:
                # Connect to the validated address, not the name. TLS still
                # verifies against the original hostname (httpcore passes it to
                # start_tls separately).
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout, OSError) as exc:
                last_error = exc
        assert last_error is not None  # noqa: S101
        raise last_error

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore2.AsyncNetworkStream:
        raise SsrfBlocked("Unix socket connections are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx2.AsyncHTTPTransport):
    """An HTTP transport whose every connection goes through the SSRF guard."""

    def __init__(self, *, allow_private: bool) -> None:
        # trust_env=False: proxy settings from the environment would route
        # around the guard (the proxy, not us, would resolve the target).
        super().__init__(trust_env=False)
        pool = self._pool
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=pool._ssl_context,
            max_connections=pool._max_connections,
            max_keepalive_connections=pool._max_keepalive_connections,
            keepalive_expiry=pool._keepalive_expiry,
            http1=pool._http1,
            http2=pool._http2,
            network_backend=GuardedNetworkBackend(allow_private=allow_private),
        )


def build_guarded_http_client(
    *, headers: dict[str, str] | None, allow_private: bool, connect_timeout: float
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        headers=headers,
        transport=GuardedTransport(allow_private=allow_private),
        # A server may hold a response stream open for a long time.
        timeout=httpx2.Timeout(connect_timeout, read=300.0),
        follow_redirects=False,
        trust_env=False,
    )
