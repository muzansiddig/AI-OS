"""SSRF, localhost, private-IP, cloud-metadata, scheme, and redirect URL security validator."""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass, field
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
    """Raised when a URL violates SSRF, domain allowlist, or browser security boundaries."""


@dataclass(frozen=True)
class NetworkAccessPolicy:
    """Explicit domain/protocol/endpoint allowlist with deny-by-default for internal hosts."""

    allowed_schemes: frozenset[str] = field(default_factory=lambda: frozenset({"http", "https"}))
    allowed_domains: frozenset[str] = field(default_factory=frozenset)
    allowed_endpoints: frozenset[str] = field(default_factory=frozenset)
    allow_internal_hosts: frozenset[str] = field(default_factory=frozenset)
    max_requests: int = 10
    max_redirects: int = 3
    max_response_bytes: int = 131_072
    request_timeout_seconds: float = 8.0
    max_retries: int = 1

    def domain_allowed(self, hostname: str) -> bool:
        if not self.allowed_domains:
            return True
        host = hostname.strip().lower().rstrip(".")
        for entry in self.allowed_domains:
            pat = entry.strip().lower().rstrip(".")
            if not pat:
                continue
            if pat.startswith("*."):
                suffix = pat[1:]  # ".example.org"
                if host.endswith(suffix) and len(host) > len(suffix):
                    return True
            elif host == pat:
                return True
        return False

    def endpoint_allowed(self, url: str) -> bool:
        if not self.allowed_endpoints:
            return True
        low_url = url.strip().lower()
        return any(low_url.startswith(ep.strip().lower()) for ep in self.allowed_endpoints if ep.strip())

    def internal_host_explicitly_authorized(self, hostname: str, *, has_internal_scope: bool) -> bool:
        if not has_internal_scope or not self.allow_internal_hosts:
            return False
        host = hostname.strip().lower().rstrip(".")
        return host in {h.strip().lower().rstrip(".") for h in self.allow_internal_hosts if h.strip()}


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
    policy: NetworkAccessPolicy | None = None,
    has_internal_scope: bool = False,
) -> str:
    """Validate a URL against SSRF, localhost, private networks, metadata endpoints, schemes, and explicit allowlists."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise URLSecurityError("URL cannot be empty.")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = policy.allowed_schemes if policy is not None else ALLOWED_SCHEMES
    if scheme not in allowed_schemes:
        raise URLSecurityError(f"Blocked URL scheme '{scheme or 'missing'}'; only {sorted(allowed_schemes)} allowed.")

    if parsed.username or parsed.password:
        raise URLSecurityError("URLs containing embedded credentials are not permitted.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise URLSecurityError("URL must specify a valid hostname.")

    explicitly_authorized_internal = (
        policy is not None and policy.internal_host_explicitly_authorized(hostname, has_internal_scope=has_internal_scope)
    )

    if not explicitly_authorized_internal:
        if hostname in BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in BLOCKED_SUFFIXES):
            raise URLSecurityError(f"Blocked internal/local hostname: '{hostname}'.")

    # Enforce explicit domain & endpoint allowlists whenever configured
    if policy is not None:
        if not explicitly_authorized_internal and not policy.domain_allowed(hostname):
            raise URLSecurityError(
                f"Hostname '{hostname}' is not in the allowed network domains allowlist."
            )
        if not policy.endpoint_allowed(cleaned):
            raise URLSecurityError(
                f"Endpoint '{cleaned}' is not in the allowed network endpoints allowlist."
            )

    # Direct IP literal check (handles IPv4, decimal/hex/octal handled via socket/ipaddress, IPv6)
    try:
        ipaddress.ip_address(hostname)
        if not explicitly_authorized_internal and _is_blocked_ip(hostname):
            raise URLSecurityError(f"Blocked non-public IP address: '{hostname}'.")
        return cleaned
    except ValueError:
        pass

    # Block sneaky numeric/octal/hex IP encodings (e.g., 0x7f000001, 2130706433, 0177.0.0.1)
    if re.fullmatch(r"(?:0x[0-9a-f]+|\d+)", hostname) or re.fullmatch(r"0\d+(?:\.\d+){1,3}", hostname):
        raise URLSecurityError(f"Blocked obfuscated numeric host: '{hostname}'.")

    # DNS resolution check to prevent DNS rebinding to private/loopback/metadata IPs
    if not explicitly_authorized_internal:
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
    policy: NetworkAccessPolicy | None = None,
    has_internal_scope: bool = False,
) -> str:
    """Validate an HTTP redirect target against SSRF AND active domain/endpoint allowlist."""
    target = urljoin(from_url, location)
    return validate_url(
        target,
        resolver=resolver,
        policy=policy,
        has_internal_scope=has_internal_scope,
    )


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
