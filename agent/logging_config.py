"""Logging configuration for wechat-agent.

Features:
- Daily rotating file handler
- Sensitive content masking (verification codes, passwords, IDs, bank cards, addresses)
- trace_id injection via logging filter
"""

from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import threading
from logging import Filter, LogRecord
from pathlib import Path
from typing import Any


# ── Sensitive content patterns ─────────────────────────────────────────

_SENSITIVE_PATTERNS = [
    # Verification codes (4-8 digits, standalone)
    (re.compile(r"\b\d{4,8}\b"), "[REDACTED-CODE]"),
    # Phone numbers
    (re.compile(r"\b1[3-9]\d{9}\b"), "[REDACTED-PHONE]"),
    # ID card (18 digits, possibly with X)
    (re.compile(r"\b\d{17}[\dXx]\b"), "[REDACTED-ID]"),
    # Bank card (16-19 digits)
    (re.compile(r"\b\d{16,19}\b"), "[REDACTED-CARD]"),
    # Password-like: password/pwd followed by value
    (re.compile(r"(password|pwd|密码)\s*[:=]\s*\S+", re.IGNORECASE), r"\1=[REDACTED]"),
    # Address patterns
    (re.compile(r"[一-鿿]+(?:路|街|道|巷|弄|号|室|栋|单元)[一-鿿0-9]*"), "[REDACTED-ADDR]"),
]

_SENSITIVE_KEYS = {"password", "pwd", "token", "secret", "api_key", "id_card", "bank_card"}


class _SensitiveFilter(Filter):
    """Filter that redacts sensitive content from log records."""

    def filter(self, record: LogRecord) -> bool:
        if isinstance(record.msg, str):
            for pattern, replacement in _SENSITIVE_PATTERNS:
                record.msg = pattern.sub(replacement, record.msg)
        if record.args:
            if isinstance(record.args, dict):
                for key in list(record.args.keys()):
                    if any(sk in key.lower() for sk in _SENSITIVE_KEYS):
                        record.args[key] = "[REDACTED]"
        return True


class _TraceIdFilter(Filter):
    """Inject trace_id into log records using thread-local storage."""

    _thread_local = threading.local()

    @classmethod
    def set_trace_id(cls, trace_id: str) -> None:
        cls._thread_local.trace_id = trace_id

    @classmethod
    def clear_trace_id(cls) -> None:
        cls._thread_local.trace_id = "-"

    def filter(self, record: LogRecord) -> bool:
        record.trace_id = getattr(self._thread_local, "trace_id", "-")
        return True


def setup_logging(
    log_file: str = "logs/app.log",
    log_level: str = "INFO",
    log_max_bytes: int = 10_485_760,
    log_backup_count: int = 5,
) -> logging.Logger:
    """Configure and return the root application logger."""
    logger = logging.getLogger("wechat_agent")
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    logger.propagate = False

    # Avoid duplicate handlers
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(trace_id)s %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console handler
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG)
    console.setFormatter(formatter)
    console.addFilter(_SensitiveFilter())
    console.addFilter(_TraceIdFilter())
    logger.addHandler(console)

    # File handler with rotation
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    file_handler = logging.handlers.RotatingFileHandler(
        filename=str(log_path),
        maxBytes=log_max_bytes,
        backupCount=log_backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(_SensitiveFilter())
    file_handler.addFilter(_TraceIdFilter())
    logger.addHandler(file_handler)

    return logger


def get_logger(name: str) -> logging.Logger:
    """Get a child logger."""
    return logging.getLogger(f"wechat_agent.{name}")


def set_trace_id(trace_id: str) -> None:
    _TraceIdFilter.set_trace_id(trace_id)


def clear_trace_id() -> None:
    _TraceIdFilter.clear_trace_id()
