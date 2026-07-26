"""Contact context isolation for wechat-agent.

Each contact gets their own conversation context:
- Recent messages (last 10-12)
- Contact relationship info
- Reply style hints
- Knowledge from knowledge/contacts/

Never leak context between contacts.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from agent.config import get_config, resolve_data_dir
from agent.database import get_conn, get_recent_messages
from agent.logging_config import get_logger

logger = get_logger("context")

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_KNOWLEDGE_DIR = _PROJECT_ROOT / "knowledge"
_CONTACTS_DIR = _KNOWLEDGE_DIR / "contacts"


def get_knowledge_dir() -> Path:
    return _KNOWLEDGE_DIR


def get_contact_knowledge_path(chat_name: str) -> Path | None:
    """Find the knowledge file for a contact."""
    safe_name = _sanitize_filename(chat_name)
    candidates = [
        _CONTACTS_DIR / f"{safe_name}.md",
        _CONTACTS_DIR / f"{chat_name}.md",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def load_contact_knowledge(chat_name: str) -> str:
    """Load knowledge file for a contact. Returns empty string if not found."""
    path = get_contact_knowledge_path(chat_name)
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except Exception as exc:
        logger.warning("Failed to load knowledge for %s: %s", chat_name, exc)
        return ""


def load_profile() -> str:
    """Load the user's personal profile."""
    path = _KNOWLEDGE_DIR / "profile.md"
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return ""


def build_context(
    chat_name: str,
    max_messages: int = 12,
) -> dict[str, Any]:
    """Build isolated context for a specific contact/chat.

    Returns a dict with:
    - profile: user's personal profile
    - contact_knowledge: per-contact knowledge
    - recent_messages: list of recent messages (sender, content, direction)
    - chat_name: the chat name
    """
    conn = get_conn(get_config().storage.db_path)
    messages = get_recent_messages(conn, chat_name, limit=max_messages)

    # Build message list (no cross-contamination)
    msg_list = []
    for msg in messages:
        msg_list.append({
            "sender": msg.sender_name,
            "content": msg.content,
            "direction": msg.direction.value,
            "time": msg.message_time.isoformat() if msg.message_time else None,
        })

    return {
        "chat_name": chat_name,
        "profile": load_profile(),
        "contact_knowledge": load_contact_knowledge(chat_name),
        "recent_messages": msg_list,
    }


def format_context_for_prompt(context: dict[str, Any]) -> str:
    """Format context dict into a prompt string."""
    parts = []

    if context.get("profile"):
        parts.append(f"[USER PROFILE]\n{context['profile']}")

    if context.get("contact_knowledge"):
        parts.append(f"[CONTACT KNOWLEDGE: {context['chat_name']}]\n{context['contact_knowledge']}")

    if context.get("recent_messages"):
        parts.append("[RECENT CONVERSATION]")
        for m in context["recent_messages"][-12:]:
            direction = "You" if m["direction"] == "sent" else m["sender"]
            time_str = m.get("time", "")[:19] if m.get("time") else ""
            parts.append(f"  [{time_str}] {direction}: {m['content']}")

    return "\n\n".join(parts)


def _sanitize_filename(name: str) -> str:
    """Convert a chat name to a safe filename."""
    import re
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()
