# Author: Praharsha Nelaturi (94725656)
# File: agents/llm_json.py — asks the LLM for JSON, validates it, and retries once with the error
"""Shared helper for agents that need a validated JSON reply.

:func:`ask_json` makes one ``chat()`` call in JSON mode, parses the reply, and runs a validator on it.
If either step fails, it asks once more and tells the model what was wrong. The usage of every call
(the retry included) is added up and returned, so the orchestrator counts it.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, TypeVar


from common.llm_client import LLMError, chat
from common.mcp_client import agent_error
from common.schemas import Usage

T = TypeVar("T")


class ReplyInvalid(ValueError):
    """Raised by a validator when the model's JSON is well formed but not what was asked for."""


def _parse(text: str) -> Any:
    """Parse a JSON reply, tolerating a markdown fence around it.

    Args:
        text: the model's reply.

    Returns:
        The parsed JSON value.

    Raises:
        ValueError: if the text is not valid JSON.
    """
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
        body = body.rsplit("```", 1)[0]
    return json.loads(body)


def ask_json(system: str, user: str, agent: str, validate: Callable[[Any], T],
             use_cache: bool = True, retries: int = 1, spent: Usage | None = None) -> tuple[T, Usage]:
    """Ask for JSON and return the validated value, retrying with the error message.

    Args:
        system: system prompt.
        user: user message.
        agent: short agent name (selects model, token cap and cache key).
        validate: turns parsed JSON into the wanted value; raises ``ValueError`` (pydantic's
            ``ValidationError`` and :class:`ReplyInvalid` included) when it is not acceptable.
        use_cache: passed to ``chat()``.
        retries: extra attempts after the first one.
        spent: usage the caller already spent on earlier calls; it is added to the usage carried by
            the error, so a failed agent's whole usage is still counted (see ``agent_error``).

    Returns:
        (validated value, usage of every call made).

    Raises:
        ToolError: if the LLM cannot be reached, or no attempt produced a valid reply. It carries
            ``spent`` plus the usage of this call's attempts.
    """
    spent = spent or Usage()
    usage = Usage()
    message = user
    error = ""
    for _ in range(retries + 1):
        try:
            reply = chat(system, message, agent, json_mode=True, use_cache=use_cache)
        except LLMError as exc:
            raise agent_error(f"{agent}: {exc}", spent + usage) from exc
        usage = usage + reply.usage
        try:
            return validate(_parse(reply.text)), usage
        except ValueError as exc:
            error = " ".join(str(exc).split())[:300] or type(exc).__name__
            message = (f"{user}\n\nYour previous reply was rejected: {error}\n"
                       "Reply again with valid JSON only, following the format exactly.")
    raise agent_error(f"{agent}: no valid JSON after {retries + 1} attempts ({error})", spent + usage)
