# Author: Praharsha Nelaturi (94725656)
# File: tests/test_llm_json.py — tests for the agents' JSON-reply helper (parse, validate, retry)
"""Tests for agents/llm_json.py with FakeLLM. No Ollama needed."""
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agents.llm_json import ReplyInvalid, ask_json
from common import llm_client
from common.llm_client import LLMError
from common.schemas import Feature


def _identity(data):
    """Accept any parsed JSON unchanged.

    Args:
        data: parsed JSON.

    Returns:
        The same value.
    """
    return data


def test_valid_reply_takes_one_call(fake_llm):
    """A valid first reply is returned with the usage of exactly one call."""
    fake_llm({"requirements": [{"text": {"a": 1}}]})
    value, usage = ask_json("sys", "user", "requirements", _identity)
    assert value == {"a": 1}
    assert usage.calls == 1


def test_invalid_json_is_retried_and_both_calls_count(fake_llm):
    """Broken JSON triggers one retry that names the problem; usage covers both calls."""
    fake = fake_llm({"requirements": ["{not json", {"text": {"a": 2}}]})
    value, usage = ask_json("sys", "user", "requirements", _identity)
    assert value == {"a": 2}
    assert usage.calls == 2
    retry_prompt = fake.requests[1]["messages"][-1]["content"]
    assert retry_prompt.startswith("user") and "rejected" in retry_prompt


def test_validator_error_is_sent_back_to_the_model(fake_llm):
    """A pydantic error on the first reply is quoted in the retry prompt."""
    fake = fake_llm({"requirements": [{"text": {"id": "FR1"}}, {"text": {"id": "FR1", "name": "Add"}}]})
    feature, usage = ask_json("sys", "user", "requirements", Feature.model_validate)
    assert feature.name == "Add" and usage.calls == 2
    assert "name" in fake.requests[1]["messages"][-1]["content"]


def test_gives_up_after_one_retry_with_tool_error(fake_llm):
    """Two rejected replies raise ToolError carrying the last reason."""
    fake = fake_llm({"requirements": [{"text": {"a": 1}}]})

    def reject(data):
        """Reject every reply.

        Args:
            data: parsed JSON.

        Raises:
            ReplyInvalid: always.
        """
        raise ReplyInvalid("always wrong")

    with pytest.raises(ToolError, match="always wrong"):
        ask_json("sys", "user", "requirements", reject)
    assert len(fake.requests) == 2


def test_markdown_fence_around_json_is_accepted(fake_llm):
    """A reply wrapped in a ```json fence still parses."""
    fake_llm({"architect": ['```json\n{"ok": true}\n```']})
    value, _ = ask_json("sys", "user", "architect", _identity)
    assert value == {"ok": True}


def test_unreachable_llm_becomes_tool_error():
    """An LLMError (e.g. Ollama not running) reaches the caller as a ToolError with its message."""
    class DownBackend:
        """Backend that always fails like an unreachable Ollama."""

        cacheable = False

        def complete(self, **request):
            """Fail every request.

            Args:
                **request: ignored.

            Raises:
                LLMError: always.
            """
            raise LLMError("Cannot reach Ollama")

    llm_client.set_backend(DownBackend())
    with pytest.raises(ToolError, match="Cannot reach Ollama"):
        ask_json("sys", "user", "requirements", _identity)
