"""Configuration loading with strict Pydantic validation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class OllamaConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "http://127.0.0.1:11434"
    model: str = "qwen3.5:4b"
    think: bool = False
    stream: bool = False
    temperature: float = Field(gt=0.0, le=2.0, default=0.3)
    top_p: float = Field(gt=0.0, le=1.0, default=0.85)
    num_ctx: int = Field(gt=0, default=4096)
    max_tokens: int = Field(gt=0, default=200)
    timeout_seconds: int = Field(gt=0, default=45)
    retry_count: int = Field(ge=0, le=3, default=1)


class WechatConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    listen_chats: list[str] = Field(default_factory=list)
    user_idle_seconds: float = Field(ge=1.0, le=300.0, default=3.0)
    auto_send_idle_seconds: float = Field(ge=1.0, le=300.0, default=3.0)


class MergeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_wait_seconds: float = Field(gt=0, default=3.0)
    max_messages: int = Field(gt=0, le=50, default=10)
    max_wait_seconds: float = Field(gt=0, default=10.0)
    max_chars: int = Field(gt=0, le=10000, default=2000)


class ReplyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_interval_seconds: float = Field(gt=0, default=5.0)
    global_max_per_minute: int = Field(ge=1, le=100, default=6)
    group_max_per_minute: int = Field(ge=1, le=20, default=1)
    confidence_threshold: float = Field(ge=0.0, le=1.0, default=0.85)
    human_takeover_seconds: int = Field(ge=1, le=3600, default=3)


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    db_path: str = "data/wechat_agent.db"
    old_message_max_age_seconds: int = Field(gt=0, default=300)


class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    log_file: str = "logs/app.log"
    log_level: str = "INFO"
    log_max_bytes: int = Field(gt=0, default=10_485_760)
    log_backup_count: int = Field(ge=1, le=20, default=5)


class RecoveryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_interval_seconds: int = Field(gt=0, default=30)
    max_consecutive_errors: int = Field(ge=1, le=10, default=3)
    pause_resume_minutes: int = Field(gt=0, default=10)


class ApplicationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = "wechat-agent"
    version: str = "1.0.0"
    mode: str = "draft"  # draft | auto


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    application: ApplicationConfig
    wechat: WechatConfig = Field(default_factory=WechatConfig)
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    merge: MergeConfig = Field(default_factory=MergeConfig)
    reply: ReplyConfig = Field(default_factory=ReplyConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)


def load_config(config_path: str | Path = "config.yaml") -> Config:
    """Load and validate configuration from YAML file.

    Raises SystemExit on invalid config — the agent must not start with bad config.
    """
    path = Path(config_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent.parent / path

    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(path, "r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    try:
        return Config(**raw)
    except ValidationError as exc:
        errors = []
        for e in exc.errors():
            loc = ".".join(str(p) for p in e["loc"])
            msg = e["msg"]
            errors.append(f"  {loc}: {msg}")
        raise ValueError(f"Configuration validation failed:\n" + "\n".join(errors)) from exc


def resolve_data_dir(config: Config) -> Path:
    """Return the data directory path, creating it if needed."""
    db_path = Path(config.storage.db_path)
    return db_path.parent.resolve()


# ── Singleton ──────────────────────────────────────────────────────────
_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = load_config()
    return _config


def reset_config() -> None:
    """Reset cached config (useful in tests)."""
    global _config
    _config = None
