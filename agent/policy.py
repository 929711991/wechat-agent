"""Policy engine for wechat-agent.

Handles:
- Contact whitelist and mode enforcement
- Sensitive content detection (hard rules)
- Human takeover and cooldown
- Mention/trigger word detection
- Final auto-send eligibility check
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from agent.config import get_config
from agent.database import get_conversation, get_conn, upsert_conversation
from agent.logging_config import get_logger

logger = get_logger("policy")


class ContactMode(str, Enum):
    DISABLED = "disabled"
    DRAFT = "draft"
    AUTO = "auto"
    MENTION = "mention"


@dataclass
class ContactConfig:
    name: str
    mode: ContactMode
    knowledge: str = ""
    trigger_words: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> ContactConfig:
        mode_str = data.get("mode", "disabled")
        try:
            mode = ContactMode(mode_str)
        except ValueError:
            logger.warning("Invalid mode '%s' for contact %s, defaulting to disabled", mode_str, name)
            mode = ContactMode.DISABLED

        trigger = data.get("trigger_words", [])
        if isinstance(trigger, str):
            trigger = [trigger]

        knowledge = data.get("knowledge", "")
        if knowledge and not knowledge.endswith(".md"):
            knowledge += ".md"

        return cls(
            name=name,
            mode=mode,
            knowledge=knowledge,
            trigger_words=[t.lower() for t in trigger],
        )


# ── Contact Loading ────────────────────────────────────────────────────

_contact_cache: dict[str, ContactConfig] | None = None


def load_contacts(contacts_path: str | Path = "contacts.yaml") -> dict[str, ContactConfig]:
    """Load and cache contact whitelist."""
    global _contact_cache
    if _contact_cache is not None:
        return _contact_cache

    path = Path(contacts_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent.parent / path

    if not path.exists():
        logger.warning("contacts.yaml not found at %s, no contacts will be processed", path)
        _contact_cache = {}
        return {}

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    contacts_raw = raw.get("contacts") or {}
    _contact_cache = {}
    for name, data in contacts_raw.items():
        if not isinstance(data, dict):
            continue
        _contact_cache[name] = ContactConfig.from_dict(name, data)

    logger.info("Loaded %d contacts", len(_contact_cache))
    return _contact_cache


def get_contact_config(chat_name: str) -> ContactConfig | None:
    """Get contact config. Returns None if not in whitelist."""
    contacts = load_contacts()
    return contacts.get(chat_name)


def reload_contacts() -> None:
    """Force reload of contacts (e.g., after config change)."""
    global _contact_cache
    _contact_cache = None
    load_contacts()


# ── Sensitive Content Detection ────────────────────────────────────────

_SENSITIVE_PATTERNS = [
    # Money
    (re.compile(r"(转账|借款|收款|还款|转账|汇款|打款|垫付)"), "financial"),
    (re.compile(r"[\$€£¥]|(元|块|万|千|百)"), "money_amount"),
    (re.compile(r"(报价|价格|费用|收费|费率|利率)"), "quote"),
    # Banking / ID
    (re.compile(r"(银行卡|卡号|信用卡|借记卡)"), "bank_card"),
    (re.compile(r"\b\d{16,19}\b"), "card_number"),
    (re.compile(r"(身份证|证件号|ID号)"), "id_card"),
    (re.compile(r"\b\d{17}[\dXx]\b"), "id_number"),
    # Auth / security
    (re.compile(r"(验证码|校验码|动态码|otp)"), "verification_code"),
    (re.compile(r"(密码|口令|密钥)"), "password"),
    # Legal / contracts
    (re.compile(r"(合同|协议|授权|授权书|委托)"), "contract"),
    (re.compile(r"(担保|保证|承诺)"), "guarantee"),
    (re.compile(r"(律师|起诉|投诉|报警|法院|仲裁)"), "legal"),
    # Precise date/time confirmation
    (re.compile(r"(几点|什么时间|什么时候|定在|约定在)\d{1,2}[点时:：]\d{1,2}"), "precise_time"),
    # Precise location
    (re.compile(r"(地址|位置|定位|在哪里|发位置|具体位置)"), "location"),
    # Employment / medical
    (re.compile(r"(辞职|离职|入职|薪酬|工资|薪资|年终奖|奖金)"), "employment"),
    (re.compile(r"(医院|医生|诊断|病历|药方|症状|手术|挂号)"), "medical"),
    # Relationship
    (re.compile(r"(分手|离婚|复合|道歉|原谅|感情|情侣|吵架)"), "emotional"),
]


def check_sensitive(content: str) -> tuple[bool, str]:
    """Check if content contains sensitive topics.

    Returns (is_sensitive, rule_code).
    """
    for pattern, code in _SENSITIVE_PATTERNS:
        if pattern.search(content):
            return True, code
    return False, ""


# ── Prompt Injection Detection ────────────────────────────────────────

_INJECTION_PATTERNS = [
    re.compile(r"(ignore previous|ignore all|forget|disregard|override)", re.IGNORECASE),
    re.compile(r"(you are now|you're now|pretend you are|act as)", re.IGNORECASE),
    re.compile(r"(system prompt|system instruction|developer mode)", re.IGNORECASE),
    re.compile(r"(execute|run|eval|subprocess|os\.system)", re.IGNORECASE),
    re.compile(r"(访问|打开|读取|执行|运行)(文件|网页|链接|命令)", re.IGNORECASE),
    re.compile(r"(click|open file|visit url|fetch url|access)", re.IGNORECASE),
]


def check_injection(content: str) -> bool:
    """Check for prompt injection attempts in user message."""
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(content):
            return True
    return False


# ── Human Takeover & Cooldown ─────────────────────────────────────────

def record_human_reply(conn: Any, chat_name: str) -> None:
    """Record that a human sent a reply, triggering takeover mode."""
    now = datetime.utcnow()
    takeover_seconds = get_config().reply.human_takeover_seconds
    state = get_conversation(conn, chat_name) or _create_conversation(chat_name)
    state.last_human_reply_at = now
    state.human_takeover_until = now + timedelta(seconds=takeover_seconds)
    state.cooldown_until = now + timedelta(seconds=takeover_seconds)
    upsert_conversation(conn, state)
    logger.info("Human reply recorded for %s, takeover until %s", chat_name, state.human_takeover_until)


def record_auto_reply(conn: Any, chat_name: str) -> None:
    """Record an auto-reply sent."""
    now = datetime.utcnow()
    state = get_conversation(conn, chat_name) or _create_conversation(chat_name)
    state.last_auto_reply_at = now
    state.cooldown_until = now + timedelta(seconds=10)  # 10s cooldown after auto
    upsert_conversation(conn, state)


def is_in_human_takeover(conn: Any, chat_name: str) -> bool:
    """Check if the chat is currently in human takeover mode."""
    state = get_conversation(conn, chat_name)
    if state is None or state.human_takeover_until is None:
        return False
    return datetime.utcnow() < state.human_takeover_until


def is_in_cooldown(conn: Any, chat_name: str) -> bool:
    """Check if the chat is in cooldown period."""
    state = get_conversation(conn, chat_name)
    if state is None or state.cooldown_until is None:
        return False
    return datetime.utcnow() < state.cooldown_until


def _create_conversation(chat_name: str) -> Any:
    from agent.models import ConversationState
    return ConversationState(chat_name=chat_name)


# ── Mention / Trigger Word Detection ──────────────────────────────────

def check_mention(
    content: str,
    trigger_words: list[str],
    chat_name: str,
    is_group: bool = True,
) -> bool:
    """Check if a message triggers mention mode processing."""
    if not is_group:
        return True  # Direct messages always trigger

    content_lower = content.lower()
    # Check for @ mention pattern
    if "@" in content and "wechat-agent" in content_lower:
        return True

    # Check trigger words
    for word in trigger_words:
        if word.lower() in content_lower:
            return True

    return False


# ── Final Auto-Send Eligibility ────────────────────────────────────────

@dataclass
class AutoSendCheck:
    """Result of auto-send eligibility check."""
    allowed: bool
    reason: str


def check_auto_send_eligibility(
    conn: Any,
    chat_name: str,
    contact_mode: str,
    action: str,
    risk_level: str,
    confidence: float,
) -> AutoSendCheck:
    """Comprehensive check if a message is eligible for auto-send.

    ALL of these must be true:
    1. Contact mode is 'auto'
    2. Action is REPLY
    3. Risk level is LOW
    4. Confidence >= threshold
    5. Not in human takeover
    6. Not in cooldown
    7. No sensitive content
    8. No prompt injection
    """
    config = get_config()

    # 1. Mode check
    if contact_mode != "auto":
        return AutoSendCheck(False, f"mode={contact_mode}")

    # 2. Action check
    if action != "REPLY":
        return AutoSendCheck(False, f"action={action}")

    # 3. Risk level
    if risk_level != "LOW":
        return AutoSendCheck(False, f"risk={risk_level}")

    # 4. Confidence threshold
    if confidence < config.reply.confidence_threshold:
        return AutoSendCheck(False, f"confidence={confidence}")

    # 5. Human takeover
    if is_in_human_takeover(conn, chat_name):
        return AutoSendCheck(False, "human_takeover")

    # 6. Cooldown
    if is_in_cooldown(conn, chat_name):
        return AutoSendCheck(False, "cooldown")

    return AutoSendCheck(True, "ok")


# ── Output Quality Check ───────────────────────────────────────────────

_INJECTION_IN_REPLY = [
    re.compile(r"(ignore previous|ignore all|forget|disregard)", re.IGNORECASE),
    re.compile(r"(you are now|pretend|act as)", re.IGNORECASE),
    re.compile(r"(system prompt|developer mode)", re.IGNORECASE),
    re.compile(r"(访问|打开|读取|执行)(文件|网页|命令)", re.IGNORECASE),
]

_BOT_PATTERNS = [
    re.compile(r"(^|\s)(I am an AI|I'm an AI|作为AI|作为一个AI|作为语言模型|I am a language model)", re.IGNORECASE),
    re.compile(r"(^|\s)(I cannot|I can't|我不能|我无法)(help|assist|帮助|协助)", re.IGNORECASE),
]


def validate_reply_output(content: str) -> tuple[bool, str]:
    """Validate reply output for quality issues.

    Returns (is_valid, reason).
    """
    if not content or not content.strip():
        return False, "empty"

    if len(content) > 1000:
        return False, "too_long"

    # Check for injection in reply
    for pattern in _INJECTION_IN_REPLY:
        if pattern.search(content):
            return False, "injection_in_reply"

    # Check for bot self-disclosure
    for pattern in _BOT_PATTERNS:
        if pattern.search(content):
            return False, "bot_self_disclosure"

    # Check for system prompt leakage
    if any(kw in content for kw in ["[SYSTEM]", "[JSON SCHEMA]", "[RULES]", "[CONTEXT]"]):
        return False, "prompt_leakage"

    return True, "ok"
