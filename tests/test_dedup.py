"""Tests for message deduplication (Step 11)."""

import hashlib
import pytest
from datetime import datetime, timedelta
from unittest.mock import patch

from agent.models import (
    Message,
    MessageType,
    Direction,
    compute_fingerprint,
    normalize_text,
    short_window_fingerprint,
)


class TestNormalizeText:
    def test_nfkc_normalization(self):
        """NFKC normalization should unify full-width and half-width characters."""
        # Full-width space
        assert "a b" == normalize_text("a　b")
        # Full-width parentheses
        assert "a(b)c" == normalize_text("a（b）c")

    def test_line_ending_unification(self):
        """CRLF and CR should be unified to LF, then stripped."""
        assert "a\nb" == normalize_text("a\r\nb")
        assert "a\nb" == normalize_text("a\rb")
        assert "a\nb" == normalize_text("a\nb")

    def test_whitespace_stripping(self):
        """Leading/trailing whitespace removed, consecutive spaces compressed."""
        assert "a b c" == normalize_text("  a   b  c  ")

    def test_does_not_remove_all_punctuation(self):
        """Should NOT strip all punctuation."""
        result = normalize_text("你好！多少钱？谢谢~")
        assert "！" in result or "?" in result  # Some punctuation preserved
        assert "你好" in result


class TestComputeFingerprint:
    def test_same_input_same_output(self):
        """Stable inputs should produce the same fingerprint."""
        fp1 = compute_fingerprint(
            "chat1", "sender1", MessageType.TEXT,
            datetime(2024, 1, 1, 12, 0, 0), "hello"
        )
        fp2 = compute_fingerprint(
            "chat1", "sender1", MessageType.TEXT,
            datetime(2024, 1, 1, 12, 0, 0), "hello"
        )
        assert fp1 == fp2
        assert len(fp1) == 64  # SHA-256 hex

    def test_different_content_different_fingerprint(self):
        """Different content should produce different fingerprint."""
        fp1 = compute_fingerprint("chat", "sender", MessageType.TEXT, datetime.now(), "hello")
        fp2 = compute_fingerprint("chat", "sender", MessageType.TEXT, datetime.now(), "world")
        assert fp1 != fp2

    def test_different_sender_different_fingerprint(self):
        """Different sender should produce different fingerprint."""
        fp1 = compute_fingerprint("chat", "alice", MessageType.TEXT, datetime.now(), "hello")
        fp2 = compute_fingerprint("chat", "bob", MessageType.TEXT, datetime.now(), "hello")
        assert fp1 != fp2

    def test_no_time_fingerprint(self):
        """Should work without a timestamp."""
        fp = compute_fingerprint("chat", "sender", MessageType.TEXT, None, "hello")
        assert len(fp) == 64


class TestShortWindowFingerprint:
    def test_consistent_without_time(self):
        """Short window fingerprint should not include time."""
        fp1 = short_window_fingerprint("chat", "sender", "hello")
        fp2 = short_window_fingerprint("chat", "sender", "hello")
        assert fp1 == fp2

    def test_different_content(self):
        fp1 = short_window_fingerprint("chat", "sender", "hello")
        fp2 = short_window_fingerprint("chat", "sender", "world")
        assert fp1 != fp2


class TestDedupLogic:
    def test_duplicate_within_window(self):
        """Same message within 5-second window should be duplicate."""
        from agent.processor import DedupTracker
        tracker = DedupTracker()
        fp = "test_fp_123"

        assert not tracker.is_duplicate(fp)
        tracker.mark_seen(fp)
        assert tracker.is_duplicate(fp, window=timedelta(seconds=5))

    def test_not_duplicate_after_window(self):
        """Same fingerprint after window should not be duplicate."""
        from agent.processor import DedupTracker
        tracker = DedupTracker()
        fp = "test_fp_456"

        tracker.mark_seen(fp)
        # Manually set old time
        tracker._seen[fp] = datetime.utcnow() - timedelta(seconds=10)
        assert not tracker.is_duplicate(fp, window=timedelta(seconds=5))
