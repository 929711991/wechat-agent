"""Pydantic models for the wechat-agent system."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ── Enums ─────────────────────────────────────────────────────────────

class Direction(str, Enum):
    RECEIVED = "received"
    SENT = "sent"


class MessageType(str, Enum):
    TEXT = "text"
    SYSTEM = "system"
    UNSUPPORTED = "unsupported"


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    ANALYZING = "ANALYZING"
    DRAFT = "DRAFT"
    WAITING_SEND = "WAITING_SEND"
    SENDING = "SENDING"
    VERIFYING = "VERIFYING"
    SENT = "SENT"
    IGNORED = "IGNORED"
    MANUAL = "MANUAL"
    CANCELLED_BY_USER = "CANCELLED_BY_USER"
    SEND_UNCERTAIN = "SEND_UNCERTAIN"
    FAILED = "FAILED"


class Action(str, Enum):
    REPLY = "REPLY"
    IGNORE = "IGNORE"
    MANUAL = "MANUAL"


class RiskLevel(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


# ── Core Message ───────────────────────────────────────────────────────

class Message(BaseModel):
    model_config = ConfigDict(frozen=True)

    message_key: str
    boot_id: str
    chat_name: str
    sender_name: str
    message_type: MessageType
    content: str
    direction: Direction
    status: str = "received"
    message_time: Optional[datetime] = None
    received_at: datetime = Field(default_factory=datetime.utcnow)
    created_at: datetime = Field(default_factory=datetime.utcnow)


def normalize_text(text: str) -> str:
    """Normalize text for fingerprinting: NFKC, unified newlines, trim, compress spaces."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.strip()
    text = re.sub(r"[ \t]+", " ", text)
    return text


def compute_fingerprint(
    chat_name: str,
    sender_name: str,
    message_type: MessageType,
    message_time: Optional[datetime],
    raw_content: str,
) -> str:
    """Compute SHA-256 fingerprint for dedup.

    Priority: use stable fields (chat, sender, type, time, normalized content).
    When time is unstable, caller should use short-window dedup (5s) instead.
    """
    normalized = normalize_text(raw_content)
    time_str = message_time.isoformat() if message_time else "no-time"
    payload = f"{chat_name}\x00{sender_name}\x00{message_type.value}\x00{time_str}\x00{normalized}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def short_window_fingerprint(
    chat_name: str,
    sender_name: str,
    raw_content: str,
) -> str:
    """Fingerprint for 5-second short-window dedup (no stable timestamp)."""
    normalized = normalize_text(raw_content)
    payload = f"{chat_name}\x00{sender_name}\x00{normalized}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ── Model Output ───────────────────────────────────────────────────────

class ModelOutput(BaseModel):
    """Structured decision from the LLM."""
    model_config = ConfigDict(extra="forbid")

    action: Action
    riskLevel: RiskLevel = Field(alias="riskLevel")
    confidence: float = Field(ge=0.0, le=1.0)
    intent: str = Field(max_length=500)
    reply: str = Field(max_length=1000)
    reasonCode: str = Field(max_length=100, alias="reasonCode")

    @field_validator("action", mode="before")
    @classmethod
    def validate_action(cls, v):
        if isinstance(v, str):
            try:
                return Action(v.upper())
            except ValueError:
                raise ValueError(f"Invalid action: {v}. Must be REPLY, IGNORE, or MANUAL.")
        return v

    @field_validator("riskLevel", mode="before")
    @classmethod
    def validate_risk(cls, v):
        if isinstance(v, str):
            try:
                return RiskLevel(v.upper())
            except ValueError:
                raise ValueError(f"Invalid riskLevel: {v}. Must be LOW, MEDIUM, or HIGH.")
        return v

    @field_validator("confidence")
    @classmethod
    def validate_confidence(cls, v):
        if not (0.0 <= v <= 1.0):
            raise ValueError(f"Confidence must be 0.0-1.0, got {v}")
        return v


# ── Reply Task ─────────────────────────────────────────────────────────

class ReplyTask(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = None
    message_keys: str | list[str]  # list in memory, JSON string in DB
    chat_name: str
    contact_mode: str  # draft | auto | mention
    merged_content: str
    action: Action
    risk_level: Optional[RiskLevel] = None
    confidence: Optional[float] = None
    intent: str = ""
    reply_text: str = ""
    reason_code: str = ""
    status: TaskStatus = TaskStatus.PENDING
    analysis_started_at: Optional[datetime] = None
    analyzed_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    retry_count: int = 0
    error_message: str = ""
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


# ── Conversation State ─────────────────────────────────────────────────

class ConversationState(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    chat_name: str
    last_received_at: Optional[datetime] = None
    last_human_reply_at: Optional[datetime] = None
    last_auto_reply_at: Optional[datetime] = None
    human_takeover_until: Optional[datetime] = None
    cooldown_until: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=datetime.utcnow)


# ── Boot Record ────────────────────────────────────────────────────────

class BootRecord(BaseModel):
    """Records a program startup for baseline and dedup."""

    boot_id: str
    started_at: datetime
    baseline_message_key: Optional[str] = None
    baseline_message_time: Optional[datetime] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
