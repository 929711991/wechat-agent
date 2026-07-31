from unittest.mock import MagicMock, patch

from agent.models import Action, ReplyTask
from agent.sender import MessageSender


def make_task(reply_text: str = "automatic reply") -> ReplyTask:
    return ReplyTask(
        message_keys=["incoming"],
        chat_name="Alice",
        contact_mode="auto",
        merged_content="hello",
        action=Action.REPLY,
        reply_text=reply_text,
    )


def test_verify_send_retries_until_message_is_rendered():
    adapter = MagicMock()
    adapter.get_self_sent_messages.side_effect = [
        [],
        [],
        [{"content": "automatic reply"}],
    ]
    sender = MessageSender(adapter, "unused.db")

    with patch("agent.sender.time.sleep"):
        assert sender._verify_send(
            make_task(),
            attempts=3,
            interval_seconds=0,
        )

    assert adapter.get_self_sent_messages.call_count == 3


def test_verify_send_does_not_match_empty_content():
    adapter = MagicMock()
    adapter.get_self_sent_messages.return_value = [{"content": ""}]
    sender = MessageSender(adapter, "unused.db")

    assert not sender._verify_send(
        make_task(),
        attempts=1,
        interval_seconds=0,
    )
