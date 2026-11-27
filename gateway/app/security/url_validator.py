"""SSRF, localhost, private-IP, cloud-metadata, scheme, and redirect URL security validator."""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Callable
from urllib.parse import urljoin, urlparse

ALLOWED_SCHEMES = {"http", "https"}

BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "host.docker.internal",
}

BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)

# Explicit extra non-public CIDRs (carrier-grade NAT, metadata, benchmark)
EXTRA_BLOCKED_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
)

_URL_IN_TEXT_RE = re.compile(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>)\]]+)")

ResolverFn = Callable[[str], list[str]]


class URLSecurityError(PermissionError):
    """Raised when a URL violates SSRF or browser security boundaries."""


def _default_resolver(hostname: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return []
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and sockaddr[0] not in ips:
            ips.append(sockaddr[0])
    return ips


def _is_blocked_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    # Unwrap IPv4-mapped IPv6 addresses such as ::ffff:127.0.0.1 or ::ffff:169.254.169.254
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    for net in EXTRA_BLOCKED_NETWORKS:
        if ip.version == net.version and ip in net:
            return True
    return False


def validate_url(
    url: str,
    *,
    resolver: ResolverFn | None = None,
    require_dns_resolution: bool = False,
) -> str:
    """Validate a URL against SSRF, localhost, private networks, metadata endpoints, and bad schemes."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise URLSecurityError("URL cannot be empty.")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise URLSecurityError(f"Blocked URL scheme '{scheme or 'missing'}'; only http/https allowed.")

    if parsed.username or parsed.password:
        raise URLSecurityError("URLs containing embedded credentials are not permitted.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise URLSecurityError("URL must specify a valid hostname.")

    if hostname in BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in BLOCKED_SUFFIXES):
        raise URLSecurityError(f"Blocked internal/local hostname: '{hostname}'.")

    # Direct IP literal check (handles IPv4, decimal/hex/octal handled via socket/ipaddress, IPv6)
    try:
        ipaddress.ip_address(hostname)
        if _is_blocked_ip(hostname):
            raise URLSecurityError(f"Blocked non-public IP address: '{hostname}'.")
        return cleaned
    except ValueError:
        pass

    # Block sneaky numeric/octal/hex IP encodings (e.g., 0x7f000001, 2130706433, 0177.0.0.1)
    if re.fullmatch(r"(?:0x[0-9a-f]+|\d+)", hostname) or re.fullmatch(r"0\d+(?:\.\d+){1,3}", hostname):
        raise URLSecurityError(f"Blocked obfuscated numeric host: '{hostname}'.")

    # DNS resolution check to prevent DNS rebinding to private/loopback/metadata IPs
    resolve_fn = resolver if resolver is not None else _default_resolver
    resolved_ips = resolve_fn(hostname)
    if require_dns_resolution and not resolved_ips:
        raise URLSecurityError(f"Hostname could not be resolved: '{hostname}'.")
    for ip_str in resolved_ips:
        if _is_blocked_ip(ip_str):
            raise URLSecurityError(
                f"Hostname '{hostname}' resolved to blocked non-public IP '{ip_str}'."
            )

    return cleaned


def validate_redirect(
    from_url: str,
    location: str,
    *,
    resolver: ResolverFn | None = None,
) -> str:
    """Validate an HTTP redirect target (resolving relative locations safely)."""
    target = urljoin(from_url, location)
    return validate_url(target, resolver=resolver)


def extract_and_validate_urls(
    text: str,
    *,
    resolver: ResolverFn | None = None,
) -> list[str]:
    """Find every URL in a user/agent prompt and reject if ANY URL violates SSRF rules."""
    found = _URL_IN_TEXT_RE.findall(text or "")
    validated: list[str] = []
    for raw in found:
        trimmed = raw.rstrip(".,;:!?")
        validated.append(validate_url(trimmed, resolver=resolver))
    return validated
