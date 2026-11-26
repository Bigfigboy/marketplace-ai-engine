"""SSRF protection for calls to third-party agent endpoints.

Layers (all are applied on every call, not only at registration):

1. **Static URL policy** — ``https`` only, no credentials in the URL, a DNS host name (IP
   literals are refused, which also rules out decimal/octal/hex tricks), an allowed port,
   no internal-looking names (``localhost``, single-label names, ``.local``, ``.internal`` ...),
   optional allowlist of host suffixes.
2. **DNS validation** — the name is resolved (A and AAAA) and **every** address must be a
   globally routable unicast address. Private, loopback, link-local (incl. cloud metadata
   ``169.254.169.254``), CGNAT, multicast, reserved, unique-local IPv6, IPv4-mapped/NAT64/6to4
   forms that embed a non-public IPv4 — all refused.
3. **IP pinning** — the HTTP request is sent to the validated IP itself (TLS SNI and the Host
   header carry the original name, so certificates are still verified). A second DNS lookup by
   the HTTP stack can therefore not be rebound to an internal address.
4. **No redirects** — handled by the HTTP client (``follow_redirects=False``); a 3xx is an error.

Regular expressions are not used to decide whether an address is internal: the ``ipaddress``
module classifies resolved addresses.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.errors import AppError

Resolver = Callable[[str, int], list[str]]

_BLOCKED_SUFFIXES = (
    "localhost", "local", "localdomain", "internal", "intranet", "lan", "home", "corp", "private",
    "home.arpa", "in-addr.arpa", "ip6.arpa", "test", "invalid", "example", "onion",
)
_BLOCKED_NAMES = frozenset({"metadata", "metadata.google.internal", "instance-data", "kubernetes",
                            "kubernetes.default", "host.docker.internal"})
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


class EndpointError(AppError):
    """The endpoint is not allowed. Messages never contain the URL or resolved addresses."""

    status_code = 422
    code = "invalid_endpoint"


@dataclass(frozen=True)
class ValidatedEndpoint:
    url: str          # normalised original URL
    host: str         # lower-case IDNA host name (used for SNI and Host header)
    port: int
    path_query: str   # path + query to request
    addresses: tuple[str, ...]  # public addresses the name resolved to; the first is used


def system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    seen: list[str] = []
    for info in infos:
        address = info[4][0]
        if address not in seen:
            seen.append(address)
    return seen


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public_address(address: str) -> bool:
    """True only for globally routable unicast addresses (IPv4 or IPv6)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # Local-use NAT64 (operator-chosen layout) and deprecated site-local are never public.
        if ip in _NAT64_LOCAL or ip.is_site_local:
            return False
        embedded = _embedded_ipv4(ip)
        if embedded is not None:
            return is_public_address(str(embedded))
    if ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return False
    if ip.is_private or not ip.is_global:
        return False
    return True


def _host_is_ip_literal(host: str) -> bool:
    candidate = host.strip("[]")
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    # Integer / hex / octal shorthands that some resolvers accept ("2130706433", "0x7f.1").
    parts = candidate.split(".")
    return all(p and (p.isdigit() or p.lower().startswith("0x")) for p in parts)


def validate_url(url: str, *, allowed_ports: frozenset[int], allowed_suffixes: tuple[str, ...]) -> tuple[str, str, int, str]:
    """Static checks. Returns (normalised url, host, port, path+query)."""
    if not isinstance(url, str) or len(url) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise EndpointError("The endpoint URL is not valid.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise EndpointError("The endpoint URL is not valid.") from None
    if parts.scheme.lower() != "https":
        raise EndpointError("The endpoint must use HTTPS.", code="endpoint_https_required")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise EndpointError("Credentials in the endpoint URL are not allowed.")
    if parts.fragment:
        raise EndpointError("The endpoint URL must not contain a fragment.")
    raw_host = (parts.hostname or "").rstrip(".")
    if not raw_host:
        raise EndpointError("The endpoint URL has no host.")
    if _host_is_ip_literal(raw_host):
        raise EndpointError("IP addresses are not allowed as endpoints; use a public DNS name.",
                            code="endpoint_host_not_allowed")
    try:
        host = raw_host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        raise EndpointError("The endpoint host name is not valid.") from None
    if _host_is_ip_literal(host):            # e.g. full-width dots: "127。0。0。1" -> "127.0.0.1"
        raise EndpointError("IP addresses are not allowed as endpoints; use a public DNS name.",
                            code="endpoint_host_not_allowed")
    labels = host.split(".")
    if len(labels) < 2 or any(not label or len(label) > 63 for label in labels):
        raise EndpointError("The endpoint must be a fully qualified public host name.",
                            code="endpoint_host_not_allowed")
    if host in _BLOCKED_NAMES or any(host == s or host.endswith("." + s) for s in _BLOCKED_SUFFIXES):
        raise EndpointError("This host name is not allowed.", code="endpoint_host_not_allowed")
    if allowed_suffixes and not any(host == s or host.endswith("." + s) for s in allowed_suffixes):
        raise EndpointError("This host is not in the allowed list.", code="endpoint_host_not_allowed")
    effective_port = port or 443
    if effective_port not in allowed_ports:
        raise EndpointError("This port is not allowed.", code="endpoint_port_not_allowed")
    path_query = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    normalised = f"https://{host}{'' if effective_port == 443 else f':{effective_port}'}{path_query}"
    return normalised, host, effective_port, path_query


def resolve_public(host: str, port: int, resolver: Resolver) -> tuple[str, ...]:
    """Resolve ``host``; every address must be public, otherwise the endpoint is refused."""
    try:
        addresses = resolver(host, port)
    except (OSError, UnicodeError):
        raise EndpointError("The endpoint host name could not be resolved.",
                            code="endpoint_unresolvable", status_code=502) from None
    if not addresses:
        raise EndpointError("The endpoint host name could not be resolved.",
                            code="endpoint_unresolvable", status_code=502)
    if not all(is_public_address(a) for a in addresses):
        # Includes DNS rebinding attempts that mix a public and an internal record.
        raise EndpointError("The endpoint resolves to a non-public address.", code="endpoint_host_not_allowed",
                            status_code=502)
    return tuple(addresses)


def validate_endpoint(url: str, *, allowed_ports: frozenset[int], allowed_suffixes: tuple[str, ...],
                      resolver: Resolver) -> ValidatedEndpoint:
    normalised, host, port, path_query = validate_url(url, allowed_ports=allowed_ports,
                                                      allowed_suffixes=allowed_suffixes)
    addresses = resolve_public(host, port, resolver)
    return ValidatedEndpoint(url=normalised, host=host, port=port, path_query=path_query, addresses=addresses)


def same_origin(a: str, b: str) -> bool:
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme, pa.hostname, pa.port or 443) == (pb.scheme, pb.hostname, pb.port or 443)
