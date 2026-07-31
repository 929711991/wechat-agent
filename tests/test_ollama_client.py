import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.models import Action
from agent.ollama_client import call_ollama


def test_truncated_response_retries_with_complete_json_instruction():
    ollama_config = SimpleNamespace(
        host="http://127.0.0.1:11434",
        model="test-model",
        stream=False,
        think=False,
        temperature=0.3,
        top_p=0.85,
        num_ctx=4096,
        max_tokens=1200,
        timeout_seconds=45,
    )
    first_response = MagicMock()
    first_response.json.return_value = {
        "response": '{"action":"REPLY","reply":"unfinished',
        "done": True,
        "done_reason": "length",
    }
    second_response = MagicMock()
    second_response.json.return_value = {
        "response": json.dumps(
            {
                "action": "REPLY",
                "riskLevel": "LOW",
                "confidence": 0.95,
                "intent": "code example",
                "reply": "complete example",
                "reasonCode": "TECH_EXAMPLE",
            }
        ),
        "done": True,
        "done_reason": "stop",
    }
    client = MagicMock()
    client.post.side_effect = [first_response, second_response]
    client_context = MagicMock()
    client_context.__enter__.return_value = client

    with (
        patch(
            "agent.ollama_client.get_config",
            return_value=SimpleNamespace(ollama=ollama_config),
        ),
        patch("agent.ollama_client.httpx.Client", return_value=client_context),
    ):
        result = call_ollama("base prompt", max_retries=1)

    assert result is not None
    assert result.action == Action.REPLY
    assert result.reply == "complete example"
    first_payload = client.post.call_args_list[0].kwargs["json"]
    second_payload = client.post.call_args_list[1].kwargs["json"]
    assert first_payload["options"]["num_predict"] == 1200
    assert "[RETRY CORRECTION]" not in first_payload["prompt"]
    assert "[RETRY CORRECTION]" in second_payload["prompt"]
    assert second_payload["options"]["temperature"] == 0.1
