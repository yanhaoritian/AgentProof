"""Central URL and header validation for outbound target calls.

The control plane calls :func:`validate_target_url` before saving a TargetVersion,
and the runner calls it again immediately before every request. Re-validation is
deliberate: a hostname that was public when configured may later resolve to a
private or metadata address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urlsplit, urlunsplit

from agentproof.security.redaction import is_sensitive_name, redact_text


Resolver = Callable[[str, int], Awaitable[Iterable[str]]]

_HOST_BLOCKLIST = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "instance-data",
        "metadata.azure.internal",
    }
)
_METADATA_HOST_SUFFIXES = frozenset(
    {
        "metadata.google.internal",
        "metadata.azure.internal",
    }
)
_METADATA_ADDRESSES = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)
_MAINTAINER_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)
_HOP_BY_HOP_OR_CORRELATION_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "content-type",
        "expect",
        "host",
        "idempotency-key",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-agentproof-case-id",
        "x-agentproof-run-id",
        "traceparent",
    }
)
_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authenticate",
        "proxy-authorization",
        "set-cookie",
        "x-api-key",
    }
)
_FORBIDDEN_HEADERS = _HOP_BY_HOP_OR_CORRELATION_HEADERS | _CREDENTIAL_HEADERS
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_SENSITIVE_HEADER_NAME = re.compile(
    r"(?:^|[-_])(?:authorization|cookie|api[-_]?key|key|token|secret|password|credential)"
    r"(?:$|[-_])",
    re.IGNORECASE,
)


class SSRFValidationError(ValueError):
    """A target URL failed an outbound-network safety rule.

    Messages contain only rule information, never the submitted URL or resolved
    hostname, so they are safe to expose as validation details.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class HeaderValidationError(ValueError):
    """A configured request header is unsafe or syntactically invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _normalize_host(host: str) -> str:
    candidate = host.rstrip(".").lower()
    if not candidate or "%" in candidate or "\\" in candidate:
        raise SSRFValidationError("invalid_host", "Target host is invalid")
    try:
        normalized = candidate.encode("idna").decode("ascii")
    except UnicodeError:
        raise SSRFValidationError("invalid_host", "Target host is not valid IDNA") from None
    try:
        ipaddress.ip_address(normalized)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False
    labels = normalized.split(".")
    invalid_dns_name = any(
        not label
        or len(label) > 63
        or not re.fullmatch(r"[a-z0-9-]+", label)
        or label.startswith("-")
        or label.endswith("-")
        for label in labels
    )
    if len(normalized) > 253 or (not is_ip_literal and invalid_dns_name):
        raise SSRFValidationError("invalid_host", "Target host is invalid")
    return normalized


def _normalize_allowed_hosts(hosts: Iterable[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for host in hosts:
        value = str(host).strip()
        if not value:
            continue
        normalized.add(_normalize_host(value))
    return frozenset(normalized)


@dataclass(frozen=True, slots=True)
class TargetUrlPolicy:
    """Maintainer-owned outbound allowlist and protocol policy."""

    allowed_hosts: frozenset[str]
    allowed_ports: frozenset[int] = frozenset({443})
    allow_http: bool = False
    allowed_http_hosts: frozenset[str] = frozenset()
    allowed_private_hosts: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_hosts", _normalize_allowed_hosts(self.allowed_hosts))
        private_hosts = _normalize_allowed_hosts(self.allowed_private_hosts)
        http_hosts = _normalize_allowed_hosts(self.allowed_http_hosts)
        if not http_hosts <= self.allowed_hosts:
            raise ValueError("allowed_http_hosts must be a subset of allowed_hosts")
        if not private_hosts <= self.allowed_hosts:
            raise ValueError("allowed_private_hosts must be a subset of allowed_hosts")
        for host in private_hosts:
            try:
                ipaddress.ip_address(host)
            except ValueError:
                continue
            raise ValueError("allowed_private_hosts must use named service identities")
        object.__setattr__(self, "allowed_private_hosts", private_hosts)
        object.__setattr__(self, "allowed_http_hosts", http_hosts)
        ports = frozenset(int(port) for port in self.allowed_ports)
        if not ports or any(port < 1 or port > 65535 for port in ports):
            raise ValueError("allowed_ports must contain valid TCP ports")
        object.__setattr__(self, "allowed_ports", ports)


@dataclass(frozen=True, slots=True)
class ValidatedTargetUrl:
    """Canonical URL plus the complete address set observed during validation."""

    normalized_url: str
    host: str
    port: int
    resolved_addresses: tuple[str, ...]


async def system_resolver(host: str, port: int) -> tuple[str, ...]:
    """Resolve every A/AAAA address using the process' configured DNS resolver."""

    loop = asyncio.get_running_loop()
    records = await loop.getaddrinfo(
        host,
        port,
        family=socket.AF_UNSPEC,
        type=socket.SOCK_STREAM,
    )
    return tuple(str(record[4][0]) for record in records)


def _validate_ip(
    address: str,
    *,
    private_service: bool = False,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        raise SSRFValidationError(
            "invalid_dns_answer", "Target DNS returned a non-IP address"
        ) from None

    mapped = getattr(parsed, "ipv4_mapped", None)
    effective = mapped if mapped is not None else parsed
    if parsed in _METADATA_ADDRESSES or effective in _METADATA_ADDRESSES:
        raise SSRFValidationError("metadata_address", "Target resolves to metadata service")
    if private_service:
        if not any(effective in network for network in _MAINTAINER_PRIVATE_NETWORKS):
            raise SSRFValidationError(
                "private_service_address_invalid",
                "Private Target service resolved outside approved private ranges",
            )
        return parsed
    # Global-only is intentionally stricter than a hand-maintained private list:
    # it also closes reserved, documentation, benchmark, link-local and future
    # special-use ranges that should never be production Target endpoints.
    disallowed_flags = (
        "is_loopback",
        "is_private",
        "is_link_local",
        "is_multicast",
        "is_unspecified",
        "is_reserved",
    )
    if (
        not parsed.is_global
        or not effective.is_global
        or any(getattr(parsed, flag) for flag in disallowed_flags)
        or any(getattr(effective, flag) for flag in disallowed_flags)
    ):
        raise SSRFValidationError(
            "non_public_address", "Target resolves to a non-public address"
        )
    return parsed


async def validate_target_url(
    url: str,
    policy: TargetUrlPolicy,
    *,
    resolver: Resolver = system_resolver,
) -> ValidatedTargetUrl:
    """Validate and canonicalize a maintainer-allowlisted target URL.

    Every returned DNS address has passed the same address policy. Ordinary
    allowlisted hosts remain global-only. A separately declared, named private
    service must resolve entirely inside RFC1918 or IPv6 ULA space; metadata,
    loopback, link-local, public and mixed answers remain rejected.
    """

    if not isinstance(url, str) or not url or any(ord(char) < 32 for char in url):
        raise SSRFValidationError("invalid_url", "Target URL is invalid")
    if "\\" in url:
        raise SSRFValidationError("invalid_url", "Target URL is invalid")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise SSRFValidationError("invalid_url", "Target URL is invalid") from None

    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"}:
        raise SSRFValidationError("invalid_scheme", "Target URL must use HTTP or HTTPS")
    if not parsed.netloc or parsed.hostname is None:
        raise SSRFValidationError("missing_host", "Target URL must contain a host")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFValidationError("userinfo_forbidden", "Target URL cannot contain user info")
    if parsed.query:
        # P0 stores the normalized endpoint in TargetVersion.config. Rejecting
        # every query is the only deterministic way to keep arbitrary vendor
        # credential names (for example client_secret or signed-URL fields)
        # out of that immutable database snapshot.
        raise SSRFValidationError("query_forbidden", "Target URL cannot contain a query")
    if parsed.fragment:
        raise SSRFValidationError("fragment_forbidden", "Target URL cannot contain a fragment")

    host = _normalize_host(parsed.hostname)
    if host in _HOST_BLOCKLIST or any(
        host.endswith(f".{suffix}") for suffix in _METADATA_HOST_SUFFIXES
    ):
        raise SSRFValidationError("metadata_host", "Target host is a metadata service")
    if host not in policy.allowed_hosts:
        raise SSRFValidationError("host_not_allowed", "Target host is not allowlisted")
    if (
        scheme == "http"
        and not policy.allow_http
        and host not in policy.allowed_http_hosts
    ):
        raise SSRFValidationError("https_required", "Target URL must use HTTPS")

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if effective_port not in policy.allowed_ports:
        raise SSRFValidationError("port_not_allowed", "Target port is not allowlisted")
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    try:
        raw_addresses = (
            (str(literal),)
            if literal is not None
            else tuple(await resolver(host, effective_port))
        )
    except SSRFValidationError:
        raise
    except Exception:
        raise SSRFValidationError("dns_failed", "Target DNS resolution failed") from None
    if not raw_addresses:
        raise SSRFValidationError("dns_empty", "Target DNS returned no addresses")

    private_service = host in policy.allowed_private_hosts
    addresses = tuple(
        sorted(
            {
                str(_validate_ip(address, private_service=private_service))
                for address in raw_addresses
            }
        )
    )
    display_host = f"[{host}]" if literal is not None and literal.version == 6 else host
    include_port = port is not None
    authority = f"{display_host}:{effective_port}" if include_port else display_host
    normalized_url = urlunsplit(
        (scheme, authority, parsed.path or "/", parsed.query, "")
    )
    return ValidatedTargetUrl(
        normalized_url=normalized_url,
        host=host,
        port=effective_port,
        resolved_addresses=addresses,
    )


def validate_request_headers(headers: Mapping[str, str] | None) -> Mapping[str, str]:
    """Validate declarative, non-secret request headers.

    Credentials must be injected by a server-side Secret provider, never through
    user-editable mapping. Hop-by-hop/framing headers are always owned by HTTPX.
    """

    cleaned: dict[str, str] = {}
    seen: set[str] = set()
    for raw_name, raw_value in (headers or {}).items():
        name = str(raw_name).strip()
        value = str(raw_value)
        lowered = name.lower()
        if not _HEADER_NAME.fullmatch(name):
            raise HeaderValidationError("invalid_header_name", "Request header name is invalid")
        if lowered in seen:
            raise HeaderValidationError("duplicate_header", "Duplicate request header is forbidden")
        if (
            lowered in _FORBIDDEN_HEADERS
            or is_sensitive_name(lowered)
            or _SENSITIVE_HEADER_NAME.search(lowered)
        ):
            raise HeaderValidationError("forbidden_header", "Request header is server-managed")
        if lowered.startswith("proxy-") or lowered.startswith("sec-"):
            raise HeaderValidationError("forbidden_header", "Request header is server-managed")
        if any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise HeaderValidationError("invalid_header_value", "Request header value is invalid")
        if redact_text(value) != value:
            raise HeaderValidationError(
                "credential_value", "Credential-like request header value requires a Secret Ref"
            )
        seen.add(lowered)
        cleaned[name] = value
    return MappingProxyType(cleaned)


def validate_credential_headers(headers: Mapping[str, str] | None) -> Mapping[str, str]:
    """Validate trusted, runtime-only Secret headers without exposing values.

    Unlike user-editable request headers, this path permits ``Authorization``,
    ``Cookie`` and API-key headers. HTTP framing, proxy and AgentProof
    correlation headers remain server-owned.
    """

    cleaned: dict[str, str] = {}
    seen: set[str] = set()
    for raw_name, raw_value in (headers or {}).items():
        name = str(raw_name).strip()
        value = str(raw_value)
        lowered = name.lower()
        if not _HEADER_NAME.fullmatch(name):
            raise HeaderValidationError("invalid_header_name", "Credential header name is invalid")
        if lowered in seen:
            raise HeaderValidationError(
                "duplicate_header", "Duplicate credential header is forbidden"
            )
        if (
            lowered in _HOP_BY_HOP_OR_CORRELATION_HEADERS
            or lowered.startswith("proxy-")
            or lowered.startswith("sec-")
        ):
            raise HeaderValidationError(
                "forbidden_header", "Credential header is server-managed"
            )
        if any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise HeaderValidationError(
                "invalid_header_value", "Credential header value is invalid"
            )
        seen.add(lowered)
        cleaned[name] = value
    return MappingProxyType(cleaned)


def validate_credential_header_name(name: str) -> str:
    """Save-time validation for a Secret Ref's configured destination header."""

    validated = validate_credential_headers({name: "placeholder"})
    return next(iter(validated))
