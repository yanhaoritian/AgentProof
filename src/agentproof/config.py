from functools import lru_cache
from hmac import compare_digest
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


LOCAL_DEMO_SHARE_SIGNING_KEY = (
    "agentproof-local-demo-share-signing-key-public-not-secret-v1"
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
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
    openai_api_key: SecretStr | None = None
    share_signing_key: SecretStr = SecretStr(LOCAL_DEMO_SHARE_SIGNING_KEY)

    max_run_cases: int = Field(default=50, ge=1, le=50)
    max_run_concurrency: int = Field(default=5, ge=1, le=5)
    default_case_timeout_ms: int = Field(default=20_000, ge=1)
    max_api_request_bytes: int = Field(default=67_108_864, ge=1, le=268_435_456)
    max_response_bytes: int = Field(default=2_097_152, ge=1, le=2_097_152)
    max_jsonl_bytes: int = Field(default=52_428_800, ge=1, le=52_428_800)
    run_budget_units: int = Field(default=200_000, ge=1)

    allowed_target_hosts: str = "demo-agent,paperpilot-test"
    allowed_target_ports: str = "443"
    allow_http_targets: bool = False
    content_retention_days: int = Field(default=30, ge=1)
    share_link_ttl_hours: int = Field(default=168, ge=1)

    @model_validator(mode="after")
    def validate_security_settings(self) -> "Settings":
        environment = self.app_env.strip().lower()
        if self.allow_http_targets and environment != "development":
            raise ValueError("ALLOW_HTTP_TARGETS is permitted only in development")
        raw_key = self.share_signing_key.get_secret_value()
        if len(raw_key.encode("utf-8")) < 32:
            raise ValueError("SHARE_SIGNING_KEY must contain at least 32 UTF-8 bytes")
        if environment != "development" and compare_digest(
            raw_key,
            LOCAL_DEMO_SHARE_SIGNING_KEY,
        ):
            raise ValueError(
                "the public local-demo SHARE_SIGNING_KEY is forbidden outside development"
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


@lru_cache
def get_settings() -> Settings:
    return Settings()
