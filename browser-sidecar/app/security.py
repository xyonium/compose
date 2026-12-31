"""URL validation, IP classification, DNS resolution, and selector safety."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Union
from urllib.parse import urlsplit

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPChecker = Callable[[IPAddress], bool]
DNSResolver = Callable[[str, int], Awaitable[list[str]]]

BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".internal",
    ".localhost",
    ".home.arpa",
    ".localdomain",
)

BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # link-local / cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
    ipaddress.ip_network("::/96"),  # unspecified & deprecated IPv4-compatible
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64 well-known
    ipaddress.ip_network("64:ff9b:1::/48"),  # NAT64 local-use
    ipaddress.ip_network("100::/64"),  # discard-only
    ipaddress.ip_network("2001::/32"),  # Teredo
    ipaddress.ip_network("2001:db8::/32"),  # documentation
    ipaddress.ip_network("2002::/16"),  # 6to4
    ipaddress.ip_network("fc00::/7"),  # ULA
    ipaddress.ip_network("fe80::/10"),  # link-local
    ipaddress.ip_network("fec0::/10"),  # deprecated site-local
    ipaddress.ip_network("ff00::/8"),  # multicast
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HEX_OR_DEC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")

# Reject custom Playwright selector engines and chaining syntax.
_ENGINE_PREFIX_RE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9_-]*=|internal:)", re.IGNORECASE)
_FORBIDDEN_PSEUDO_RE = re.compile(
    r":(?:has-text|text|text-is|text-matches|light|visible|nth-match|left-of|right-of|above|below|near|internal)\b",
    re.IGNORECASE,
)


class SecurityError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class URLBlockedError(SecurityError):
    pass


class InvalidURLError(SecurityError):
    pass


class InvalidSelectorError(SecurityError):
    pass


@dataclass(frozen=True)
class ValidatedURL:
    raw: str
    scheme: str
    host: str
    port: int
    path: str
    query: str
    origin_target: str


def unwrap_ip(addr: IPAddress) -> IPAddress:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_public_ip(addr: IPAddress) -> bool:
    """Return True only if addr is a globally routable public unicast IP."""
    unwrapped = unwrap_ip(addr)
    if isinstance(unwrapped, ipaddress.IPv6Address) and not unwrapped.is_global:
        return False
    if (
        unwrapped.is_private
        or unwrapped.is_loopback
        or unwrapped.is_link_local
        or unwrapped.is_multicast
        or unwrapped.is_reserved
        or unwrapped.is_unspecified
        or not unwrapped.is_global
    ):
        return False
    for net in BLOCKED_NETWORKS:
        if unwrapped.version == net.version and unwrapped in net:
            return False
    return True


def _try_parse_ip(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _looks_like_obfuscated_ipv4(host: str) -> bool:
    labels = host.split(".")
    if not labels:
        return False
    if all(_HEX_OR_DEC_LABEL_RE.match(lbl) for lbl in labels):
        return True
    return False


def validate_target_host(
    host: str,
    port: int,
    allowed_ports: frozenset[int] = frozenset({80, 443}),
    *,
    ip_checker: IPChecker = is_public_ip,
) -> str:
    """Validate a hostname or IP literal and port against SSRF policy."""
    if not host or _CONTROL_CHAR_RE.search(host) or any(ch.isspace() for ch in host):
        raise InvalidURLError("invalid_host", "Invalid hostname")
    if port < 1 or port > 65535 or port not in allowed_ports:
        raise URLBlockedError("port_not_allowed", f"Port {port} is not allowed")

    normalized = host.lower().strip("[]")
    if normalized.endswith("."):
        normalized = normalized[:-1]
    if not normalized or "%" in normalized:
        raise URLBlockedError("blocked_host", "Hostname is blocked")

    ip_obj = _try_parse_ip(normalized)
    if ip_obj is not None:
        if not ip_checker(ip_obj):
            raise URLBlockedError("blocked_ip", "Target IP address is not permitted")
        return str(unwrap_ip(ip_obj))

    if _looks_like_obfuscated_ipv4(normalized):
        raise URLBlockedError("blocked_ip", "Non-canonical IP literal is not permitted")

    if normalized == "localhost" or normalized.endswith(BLOCKED_HOST_SUFFIXES):
        raise URLBlockedError("blocked_host", "Internal hostname is not permitted")

    if "." not in normalized:
        raise URLBlockedError("blocked_host", "Single-label hostname is not permitted")

    if "\\" in normalized or "@" in normalized or len(normalized) > 253:
        raise InvalidURLError("invalid_host", "Malformed hostname")

    try:
        ascii_host = normalized.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise InvalidURLError("invalid_host", "Invalid IDNA hostname") from exc

    labels = ascii_host.split(".")
    if any(not _HOSTNAME_LABEL_RE.match(lbl) for lbl in labels):
        raise InvalidURLError("invalid_host", "Invalid hostname label")

    # Re-check suffixes after IDNA normalization.
    if ascii_host == "localhost" or ascii_host.endswith(BLOCKED_HOST_SUFFIXES):
        raise URLBlockedError("blocked_host", "Internal hostname is not permitted")

    return ascii_host


def validate_url(
    raw_url: str,
    allowed_ports: frozenset[int] = frozenset({80, 443}),
    *,
    ip_checker: IPChecker = is_public_ip,
) -> ValidatedURL:
    """Validate an HTTP(S) URL strictly against SSRF and syntax rules."""
    if not isinstance(raw_url, str) or not raw_url:
        raise InvalidURLError("invalid_url", "URL must be a non-empty string")
    if raw_url != raw_url.strip() or _CONTROL_CHAR_RE.search(raw_url):
        raise InvalidURLError("invalid_url", "URL contains invalid whitespace or control characters")
    if "\\" in raw_url:
        raise InvalidURLError("invalid_url", "URL must not contain backslashes")

    parsed = urlsplit(raw_url)
    scheme = parsed.scheme.lower()
    if not scheme:
        raise InvalidURLError("invalid_url", "URL scheme is required")
    if scheme not in ("http", "https"):
        raise URLBlockedError("scheme_not_allowed", f"Scheme '{scheme}' is not allowed")

    if parsed.username is not None or parsed.password is not None:
        raise URLBlockedError("credentials_not_allowed", "URL credentials are not allowed")

    if not parsed.hostname:
        raise InvalidURLError("invalid_url", "URL hostname is required")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise InvalidURLError("invalid_url", "URL port is invalid") from exc

    port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    host = validate_target_host(parsed.hostname, port, allowed_ports, ip_checker=ip_checker)

    path = parsed.path or "/"
    query = parsed.query
    origin_target = f"{path}?{query}" if query else path

    return ValidatedURL(
        raw=raw_url,
        scheme=scheme,
        host=host,
        port=port,
        path=path,
        query=query,
        origin_target=origin_target,
    )


async def default_dns_resolver(host: str, port: int) -> list[str]:
    """Resolve host via OS resolver in the event loop executor."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host,
        port,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0]
        if "%" in ip_str:
            ip_str = ip_str.split("%", 1)[0]
        if ip_str not in seen:
            seen.add(ip_str)
            ips.append(ip_str)
    return ips


async def resolve_public_ips(
    host: str,
    port: int,
    *,
    resolver: DNSResolver = default_dns_resolver,
    ip_checker: IPChecker = is_public_ip,
) -> list[str]:
    """Resolve hostname and require EVERY returned IP to pass ip_checker."""
    ip_obj = _try_parse_ip(host)
    if ip_obj is not None:
        if not ip_checker(ip_obj):
            raise URLBlockedError("blocked_ip", "Target IP address is not permitted")
        return [str(unwrap_ip(ip_obj))]

    try:
        candidates = await resolver(host, port)
    except OSError as exc:
        raise URLBlockedError("dns_failed", "Hostname resolution failed") from exc

    if not candidates:
        raise URLBlockedError("dns_failed", "Hostname resolved to no addresses")

    validated: list[str] = []
    seen: set[str] = set()
    for raw_ip in candidates:
        parsed_ip = _try_parse_ip(raw_ip)
        if parsed_ip is None:
            raise URLBlockedError("dns_failed", "Invalid resolved IP address")
        if not ip_checker(parsed_ip):
            raise URLBlockedError("blocked_ip", "Hostname resolved to a non-public IP address")
        norm_ip = str(unwrap_ip(parsed_ip))
        if norm_ip not in seen:
            seen.add(norm_ip)
            validated.append(norm_ip)
    return validated


def validate_css_selector(selector: str) -> str:
    """Allow only safe CSS selectors; reject Playwright custom selector engines."""
    if not isinstance(selector, str):
        raise InvalidSelectorError("invalid_selector", "Selector must be a string")
    if not selector.strip():
        raise InvalidSelectorError("invalid_selector", "Selector must not be empty")
    if len(selector) > 500:
        raise InvalidSelectorError("invalid_selector", "Selector exceeds maximum length (500)")
    if _CONTROL_CHAR_RE.search(selector):
        raise InvalidSelectorError("invalid_selector", "Selector contains control characters")

    stripped = selector.strip()
    if stripped.startswith("//") or ">>" in stripped:
        raise InvalidSelectorError(
            "invalid_selector",
            "Custom selector chaining and XPath syntax are not allowed",
        )
    if _ENGINE_PREFIX_RE.match(stripped):
        raise InvalidSelectorError(
            "invalid_selector",
            "Custom selector engines (e.g. js=, text=, xpath=, role=) are not allowed",
        )
    if _FORBIDDEN_PSEUDO_RE.search(stripped):
        raise InvalidSelectorError(
            "invalid_selector",
            "Non-standard Playwright pseudo-selectors are not allowed",
        )
    return stripped
