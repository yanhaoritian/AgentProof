import re
from functools import lru_cache
from hmac import compare_digest
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


LOCAL_DEMO_SHARE_SIGNING_KEY = (
    "agentproof-local-demo-share-signing-key-public-not-secret-v1"
)


def _is_canonical_https_origin(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        ascii_host = host.encode("idna").decode("ascii").lower() if host else ""
    except (UnicodeError, ValueError):
        return False
    canonical = f"https://{ascii_host}"
    return (
        parsed.scheme == "https"
        and bool(ascii_host)
        and parsed.username is None
        and parsed.password is None
        and port is None
        and parsed.path in {"", "/"}
        and not parsed.query
        and not parsed.fragment
        and value in {canonical, f"{canonical}/"}
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    app_env: str = "development"
    app_role: Literal["api", "migrate", "worker-control", "worker-runner", "scheduler"] = (
        "api"
    )
    database_url: str = "postgresql+psycopg://agentproof:agentproof@localhost:5432/agentproof"
    artifact_root: Path = Path("artifacts")
    public_base_url: str = "http://localhost:8000"
    log_level: str = "INFO"
    agentproof_code_sha: str = "unversioned-development"
    agentproof_image_digest: str = "unversioned-development"

    casegen_provider: str = "template"
    casegen_model: str = "gpt-5.6"
    judge_provider: str = "template"
    judge_model: str = "gpt-5.6"
    control_evaluator_mode: Literal["template", "openai"] = "template"
    control_evaluator_model: str = Field(default="gpt-5.6", min_length=1, max_length=200)
    control_evaluator_base_url: str = Field(
        default="https://api.openai.com",
        min_length=1,
        max_length=2_000,
    )
    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com"
    share_signing_key: SecretStr = SecretStr(LOCAL_DEMO_SHARE_SIGNING_KEY)

    max_run_cases: int = Field(default=50, ge=1, le=50)
    max_run_concurrency: int = Field(default=5, ge=1, le=5)
    default_case_timeout_ms: int = Field(default=20_000, ge=1)
    max_api_request_bytes: int = Field(default=67_108_864, ge=1, le=268_435_456)
    max_response_bytes: int = Field(default=2_097_152, ge=1, le=2_097_152)
    max_jsonl_bytes: int = Field(default=52_428_800, ge=1, le=52_428_800)
    run_budget_units: int = Field(default=200_000, ge=1)
    source_audit_enabled: bool = False

    allowed_target_hosts: str = "demo-agent,paperpilot-test"
    allowed_target_ports: str = "443"
    allowed_http_target_hosts: str = ""
    allowed_private_target_hosts: str = ""
    allow_http_targets: bool = False
    content_retention_days: int = Field(default=30, ge=1)
    share_link_ttl_hours: int = Field(default=168, ge=1)

    @model_validator(mode="after")
    def validate_security_settings(self) -> "Settings":
        environment = self.app_env.strip().lower()
        if self.allow_http_targets and environment != "development":
            raise ValueError("ALLOW_HTTP_TARGETS is permitted only in development")
        if self.allowed_http_target_hosts.strip() and environment != "development":
            raise ValueError(
                "ALLOWED_HTTP_TARGET_HOSTS is permitted only in development"
            )
        if self.allowed_private_target_hosts.strip() and environment != "development":
            raise ValueError(
                "ALLOWED_PRIVATE_TARGET_HOSTS is permitted only in development"
            )
        raw_key = self.share_signing_key.get_secret_value()
        if len(raw_key.encode("utf-8")) < 32:
            raise ValueError("SHARE_SIGNING_KEY must contain at least 32 UTF-8 bytes")
        if (
            environment != "development"
            and self.app_role == "api"
            and compare_digest(
                raw_key,
                LOCAL_DEMO_SHARE_SIGNING_KEY,
            )
        ):
            raise ValueError(
                "the public local-demo SHARE_SIGNING_KEY is forbidden outside development"
            )
        if environment != "development":
            if "REPLACE_" in self.database_url.upper() or (
                self.app_role == "api" and "REPLACE_" in raw_key.upper()
            ):
                raise ValueError(
                    "repository placeholder credentials are forbidden outside development"
                )
            if self.app_role == "api" and not _is_canonical_https_origin(
                self.public_base_url
            ):
                raise ValueError(
                    "PUBLIC_BASE_URL must be one canonical HTTPS origin outside development"
                )
            if not re.fullmatch(r"[0-9a-f]{40}", self.agentproof_code_sha):
                raise ValueError(
                    "AGENTPROOF_CODE_SHA must be a lowercase 40-character Git SHA "
                    "outside development"
                )
            if self.agentproof_code_sha == "0" * 40:
                raise ValueError(
                    "AGENTPROOF_CODE_SHA cannot be the all-zero sentinel outside development"
                )
            if not re.fullmatch(
                r"sha256:[0-9a-f]{64}", self.agentproof_image_digest
            ):
                raise ValueError(
                    "AGENTPROOF_IMAGE_DIGEST must be a canonical Docker image ID "
                    "outside development"
                )
            if self.agentproof_image_digest == "sha256:" + ("0" * 64):
                raise ValueError(
                    "AGENTPROOF_IMAGE_DIGEST cannot be the all-zero sentinel outside development"
                )
        return self

    @property
    def allowed_target_host_set(self) -> frozenset[str]:
        return frozenset(
            item.strip().lower()
            for item in self.allowed_target_hosts.split(",")
            if item.strip()
        )

    @property
    def allowed_target_port_set(self) -> frozenset[int]:
        return frozenset(
            int(item.strip())
            for item in self.allowed_target_ports.split(",")
            if item.strip()
        )

    @property
    def allowed_private_target_host_set(self) -> frozenset[str]:
        return frozenset(
            item.strip().lower()
            for item in self.allowed_private_target_hosts.split(",")
            if item.strip()
        )

    @property
    def allowed_http_target_host_set(self) -> frozenset[str]:
        return frozenset(
            item.strip().lower()
            for item in self.allowed_http_target_hosts.split(",")
            if item.strip()
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
