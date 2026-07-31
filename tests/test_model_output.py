"""Tests for model output validation (Step 18)."""

import pytest
from pydantic import ValidationError

from agent.models import ModelOutput, Action, RiskLevel


class TestModelOutputValidation:
    def test_valid_output(self):
        """Valid model output should parse correctly."""
        data = {
            "action": "REPLY",
            "riskLevel": "LOW",
            "confidence": 0.95,
            "intent": "agreeing to meet",
            "reply": "好的，明天见",
            "reasonCode": "low_risk_agree",
        }
        output = ModelOutput(**data)
        assert output.action == Action.REPLY
        assert output.riskLevel == RiskLevel.LOW
        assert output.confidence == 0.95
        assert output.reply == "好的，明天见"

    def test_action_case_insensitive(self):
        """Action should accept lowercase and convert to enum."""
        data = {
            "action": "reply",
            "riskLevel": "LOW",
            "confidence": 0.9,
            "intent": "test",
            "reply": "hi",
            "reasonCode": "test",
        }
        output = ModelOutput(**data)
        assert output.action == Action.REPLY

    def test_invalid_action(self):
        """Invalid action should raise validation error."""
        data = {
            "action": "INVALID",
            "riskLevel": "LOW",
            "confidence": 0.9,
            "intent": "test",
            "reply": "hi",
            "reasonCode": "test",
        }
        with pytest.raises(ValidationError):
            ModelOutput(**data)

    def test_invalid_risk_level(self):
        """Invalid risk level should raise validation error."""
        data = {
            "action": "REPLY",
            "riskLevel": "INVALID",
            "confidence": 0.9,
            "intent": "test",
            "reply": "hi",
            "reasonCode": "test",
        }
        with pytest.raises(ValidationError):
            ModelOutput(**data)

    def test_confidence_out_of_range_high(self):
        """Confidence > 1.0 should fail."""
        data = {
            "action": "REPLY",
            "riskLevel": "LOW",
            "confidence": 1.5,
            "intent": "test",
            "reply": "hi",
            "reasonCode": "test",
        }
        with pytest.raises(ValidationError):
            ModelOutput(**data)

    def test_confidence_out_of_range_negative(self):
        """Confidence < 0.0 should fail."""
        data = {
            "action": "REPLY",
            "riskLevel": "LOW",
            "confidence": -0.1,
            "intent": "test",
            "reply": "hi",
            "reasonCode": "test",
        }
        with pytest.raises(ValidationError):
            ModelOutput(**data)

    def test_reply_too_long(self):
        """Reply exceeding 1000 chars should fail."""
        data = {
            "action": "REPLY",
            "riskLevel": "LOW",
            "confidence": 0.9,
            "intent": "test",
            "reply": "a" * 1001,
            "reasonCode": "test",
        }
        with pytest.raises(ValidationError):
            ModelOutput(**data)

    def test_code_example_reply_can_exceed_200_chars(self):
        data = {
            "action": "REPLY",
            "riskLevel": "LOW",
            "confidence": 0.9,
            "intent": "code example",
            "reply": "a" * 600,
            "reasonCode": "TECH_EXAMPLE",
        }

        assert len(ModelOutput(**data).reply) == 600

    def test_ignore_action(self):
        """IGNORE action should have empty reply."""
        data = {
            "action": "IGNORE",
            "riskLevel": "LOW",
            "confidence": 0.8,
            "intent": "spam",
            "reply": "",
            "reasonCode": "spam_detected",
        }
        output = ModelOutput(**data)
        assert output.action == Action.IGNORE

    def test_manual_action(self):
        """MANUAL action for sensitive content."""
        data = {
            "action": "MANUAL",
            "riskLevel": "HIGH",
            "confidence": 0.9,
            "intent": "financial request",
            "reply": "",
            "reasonCode": "sensitive:financial",
        }
        output = ModelOutput(**data)
        assert output.action == Action.MANUAL
        assert output.riskLevel == RiskLevel.HIGH


class TestJSONParsing:
    def test_parse_from_json_string(self):
        """ModelOutput should parse from JSON string."""
        import json
        data = {
            "action": "REPLY",
            "riskLevel": "LOW",
            "confidence": 0.85,
            "intent": "greeting",
            "reply": "你好",
            "reasonCode": "normal_greeting",
        }
        output = ModelOutput(**json.loads(json.dumps(data)))
        assert output.action == Action.REPLY
