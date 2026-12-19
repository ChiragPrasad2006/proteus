"""Typed runtime settings for EvidenceLens, loaded from the environment or `.env`."""

from __future__ import annotations

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ADVOCATE_MODEL = "nvidia_nim/minimaxai/minimax-m3.1-flash"
DEFAULT_SKEPTIC_MODEL = "nvidia_nim/nvidia/nemotron-3-super-120b-a12b"
DEFAULT_FRAMER_MODEL = "openrouter/deepseek/deepseek-v4.1-flash-1214"
DEFAULT_JUDGE_MODEL = "openrouter/deepseek/deepseek-v4.1-flash-1214"


class Settings(BaseSettings):
    """Application settings.

    Secrets are stored as ``SecretStr`` so they never appear in logs or reprs.
    Environment variable names are matched case-insensitively, for example
    ``nvidia_nim_api_key`` reads ``NVIDIA_NIM_API_KEY``.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Credentials (never log or print these values)
    nvidia_nim_api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    openrouter_api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    nvidia_nim_api_base: str | None = None
    openrouter_api_base: str | None = None

    # Model routing
    advocate_model: str = DEFAULT_ADVOCATE_MODEL
    skeptic_model: str = DEFAULT_SKEPTIC_MODEL
    framer_model: str = DEFAULT_FRAMER_MODEL
    judge_model: str = DEFAULT_JUDGE_MODEL

    # Runtime limits
    nim_rpm_limit: int = Field(default=32, gt=0)
    max_agent_steps: int = Field(default=3, ge=1)
    max_retries: int = Field(default=3, ge=0)
    db_path: str = "evidencelens.db"
