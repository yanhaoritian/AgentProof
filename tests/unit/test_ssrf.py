from __future__ import annotations

import pytest

from agentproof.security.redaction import REDACTED, redact_headers, redact_text, redact_value
from agentproof.security.ssrf import (
    HeaderValidationError,
    SSRFValidationError,
    TargetUrlPolicy,
    validate_credential_header_name,
    validate_credential_headers,
    validate_request_headers,
    validate_target_url,
)


def resolver_for(*addresses: str):
    async def resolve(_host: str, _port: int) -> tuple[str, ...]:
        return addresses

    return resolve


@pytest.mark.asyncio
async def test_validates_allowlisted_https_and_normalizes_idna() -> None:
    policy = TargetUrlPolicy(allowed_hosts=frozenset({"bücher.example"}))

    result = await validate_target_url(
        "https://BÜCHER.example./invoke",
        policy,
        resolver=resolver_for("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"),
    )

    assert result.host == "xn--bcher-kva.example"
    assert result.normalized_url == "https://xn--bcher-kva.example/invoke"
    assert result.port == 443
    assert set(result.resolved_addresses) == {
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "policy", "code"),
    [
        (
            "http://target.example/invoke",
            TargetUrlPolicy(
                allowed_hosts=frozenset({"target.example"}),
                allowed_ports=frozenset({80}),
            ),
            "https_required",
        ),
        (
            "ftp://target.example/invoke",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "invalid_scheme",
        ),
        (
            "https://user:password@target.example/invoke",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "userinfo_forbidden",
        ),
        (
            "https://other.example/invoke",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "host_not_allowed",
        ),
        (
            "https://target.example:8443/invoke",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "port_not_allowed",
        ),
        (
            "https://target.example/invoke?api_key=plaintext",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "query_forbidden",
        ),
        (
            "https://target.example/invoke?client_secret=plaintext",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "query_forbidden",
        ),
        (
            "https://target.example/invoke?x-amz-security-token=plaintext",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "query_forbidden",
        ),
        (
            "https://target.example/invoke?mode=synthetic",
            TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
            "query_forbidden",
        ),
    ],
)
async def test_rejects_unsafe_url_shapes(
    url: str, policy: TargetUrlPolicy, code: str
) -> None:
    with pytest.raises(SSRFValidationError) as exc_info:
        await validate_target_url(url, policy, resolver=resolver_for("93.184.216.34"))

    assert exc_info.value.code == code
    assert "plaintext" not in str(exc_info.value)
    assert "password" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.7",
        "172.16.2.3",
        "192.168.1.10",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fd00::1",
        "ff02::1",
        "::ffff:127.0.0.1",
    ],
)
async def test_rejects_every_non_public_address_class(address: str) -> None:
    policy = TargetUrlPolicy(allowed_hosts=frozenset({"target.example"}))

    with pytest.raises(SSRFValidationError) as exc_info:
        await validate_target_url(
            "https://target.example/invoke", policy, resolver=resolver_for(address)
        )

    assert exc_info.value.code in {"metadata_address", "non_public_address"}


@pytest.mark.asyncio
async def test_rejects_entire_dns_answer_if_one_address_is_private() -> None:
    policy = TargetUrlPolicy(allowed_hosts=frozenset({"target.example"}))

    with pytest.raises(SSRFValidationError) as exc_info:
        await validate_target_url(
            "https://target.example/invoke",
            policy,
            resolver=resolver_for("93.184.216.34", "10.0.0.9"),
        )

    assert exc_info.value.code == "non_public_address"


@pytest.mark.asyncio
async def test_http_requires_both_development_switch_and_port_allowlist() -> None:
    enabled = TargetUrlPolicy(
        allowed_hosts=frozenset({"target.example"}),
        allowed_ports=frozenset({80}),
        allow_http=True,
    )

    result = await validate_target_url(
        "http://target.example/invoke",
        enabled,
        resolver=resolver_for("93.184.216.34"),
    )

    assert result.normalized_url == "http://target.example/invoke"


@pytest.mark.asyncio
async def test_explicit_named_private_demo_service_passes_narrow_address_policy() -> None:
    policy = TargetUrlPolicy(
        allowed_hosts=frozenset({"demo-http-target"}),
        allowed_ports=frozenset({8081}),
        allowed_http_hosts=frozenset({"demo-http-target"}),
        allowed_private_hosts=frozenset({"demo-http-target"}),
    )

    result = await validate_target_url(
        "http://demo-http-target:8081/invoke",
        policy,
        resolver=resolver_for("172.20.0.10"),
    )

    assert result.host == "demo-http-target"
    assert result.port == 8081
    assert result.resolved_addresses == ("172.20.0.10",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "code"),
    [
        ("93.184.216.34", "private_service_address_invalid"),
        ("127.0.0.1", "private_service_address_invalid"),
        ("169.254.169.254", "metadata_address"),
    ],
)
async def test_private_demo_service_rejects_public_loopback_and_metadata(
    address: str,
    code: str,
) -> None:
    policy = TargetUrlPolicy(
        allowed_hosts=frozenset({"demo-http-target"}),
        allowed_ports=frozenset({8081}),
        allowed_http_hosts=frozenset({"demo-http-target"}),
        allowed_private_hosts=frozenset({"demo-http-target"}),
    )

    with pytest.raises(SSRFValidationError) as exc_info:
        await validate_target_url(
            "http://demo-http-target:8081/invoke",
            policy,
            resolver=resolver_for(address),
        )

    assert exc_info.value.code == code


def test_private_target_hosts_are_named_subset_and_development_only() -> None:
    with pytest.raises(ValueError, match="subset"):
        TargetUrlPolicy(
            allowed_hosts=frozenset({"target.example"}),
            allowed_private_hosts=frozenset({"demo-http-target"}),
        )
    with pytest.raises(ValueError, match="allowed_http_hosts"):
        TargetUrlPolicy(
            allowed_hosts=frozenset({"target.example"}),
            allowed_http_hosts=frozenset({"demo-http-target"}),
        )
    with pytest.raises(ValueError, match="named service identities"):
        TargetUrlPolicy(
            allowed_hosts=frozenset({"172.20.0.10"}),
            allowed_private_hosts=frozenset({"172.20.0.10"}),
        )


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "internal.local"},
        {"Connection": "keep-alive"},
        {"Transfer-Encoding": "chunked"},
        {"Content-Length": "1"},
        {"Authorization": "Bearer hidden"},
        {"X-API-Key": "hidden"},
        {"X-Vendor-Token": "hidden"},
        {"X-Debug": "Bearer credential-value"},
        {"X-Test\r\nInjected": "yes"},
        {"X-Test": "safe\r\nInjected: yes"},
        {"X-Test": "非 ASCII"},
    ],
)
def test_rejects_server_managed_or_injected_headers(headers: dict[str, str]) -> None:
    with pytest.raises(HeaderValidationError):
        validate_request_headers(headers)


def test_accepts_ordinary_declarative_headers_as_immutable_copy() -> None:
    source = {"Accept": "application/json", "X-Target-Version": "v2"}

    result = validate_request_headers(source)
    source["Accept"] = "text/plain"

    assert dict(result) == {"Accept": "application/json", "X-Target-Version": "v2"}
    with pytest.raises(TypeError):
        result["Other"] = "value"  # type: ignore[index]


def test_runtime_credential_headers_allow_auth_but_not_transport_control() -> None:
    result = validate_credential_headers(
        {"Authorization": "Bearer runtime-only", "X-Vendor-Token": "runtime-only"}
    )

    assert result["Authorization"] == "Bearer runtime-only"
    assert validate_credential_header_name("X-API-Key") == "X-API-Key"
    with pytest.raises(HeaderValidationError):
        validate_credential_header_name("Host")
    with pytest.raises(HeaderValidationError):
        validate_credential_header_name("X-AgentProof-Run-Id")


def test_redacts_common_credentials_recursively() -> None:
    secret = "sk-proj-verysecret123456"
    text = redact_text(
        f"Authorization: Bearer {secret}\napi_key={secret} token Bearer abc.def.ghi"
    )
    value = redact_value({"nested": {"access_token": secret}, "message": secret})
    headers = redact_headers({"Cookie": "sid=secret", "X-Request": secret})

    assert secret not in text
    assert secret not in repr(value)
    assert secret not in repr(headers)
    assert value["nested"]["access_token"] == REDACTED
    assert headers["Cookie"] == REDACTED


@pytest.mark.asyncio
async def test_rejects_malformed_allowlisted_dns_name_before_resolution() -> None:
    with pytest.raises(SSRFValidationError) as exc_info:
        TargetUrlPolicy(allowed_hosts=frozenset({"bad host.example"}))

    assert exc_info.value.code == "invalid_host"
