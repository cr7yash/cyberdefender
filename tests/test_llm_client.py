# Author: Yash Srivastava (90811621)
# File: tests/test_llm_client.py — tests for the LLM client, cache, FakeLLM and Ollama backend
"""Tests for common/llm_client.py. No Ollama server is needed."""
import json

import httpx
import pytest

from common import llm_client
from common.config import model_for
from common.llm_client import ChatResult, FakeLLM, LLMError, OllamaBackend, chat, tool_message
from common.schemas import Usage


# ---------- FakeLLM through chat() ----------

def test_fake_replies_in_order_then_repeats_last(fake_llm):
    """Each call pops the next reply for that agent; the last one repeats."""
    fake_llm({"coder": ["one", "two"]})
    assert [chat("s", "u", "coder").text for _ in range(3)] == ["one", "two", "two"]


def test_fake_star_entry_covers_unlisted_agents_and_json_text_is_encoded(fake_llm):
    """`*` answers any agent; non-string text is JSON-encoded."""
    fake_llm({"*": [{"text": {"app_name": "Demo"}}]})
    assert json.loads(chat("s", "u", "requirements", json_mode=True).text) == {"app_name": "Demo"}


def test_fake_returns_tool_calls_and_counts_one_call(fake_llm):
    """Scripted tool calls come back normalised, with usage for exactly one call."""
    fake_llm({"debugger": [{"tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]}]})
    reply = chat("s", "fix it", "debugger", tools=[{"type": "function", "function": {"name": "read_file"}}])
    assert reply.tool_calls == [{"name": "read_file", "arguments": {"path": "a.py"}}]
    assert reply.usage.calls == 1 and reply.usage.prompt_tokens > 0 and reply.usage.cache_hits == 0


def test_chat_builds_request_from_config(fake_llm):
    """chat() sends system + user, the agent's model and cap, json_mode and tools to the backend."""
    fake = fake_llm({"*": ["ok"]})
    chat("SYS", "USER", "coder", json_mode=True)
    req = fake.requests[0]
    assert req["messages"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USER"}]
    assert req["model"] == model_for("coder") and req["json_mode"] is True and req["tools"] is None


def test_messages_replace_user_for_tool_loops(fake_llm):
    """With `messages`, the history follows the system prompt and `user` is ignored."""
    fake = fake_llm({"*": ["ok"]})
    reply = ChatResult("", [{"name": "read_file", "arguments": {"path": "a.py"}}], Usage())
    history = [{"role": "user", "content": "task"}, reply.as_message(), tool_message("read_file", {"ok": 1})]
    chat("SYS", "ignored", "debugger", messages=history)
    sent = fake.requests[0]["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool"]
    assert sent[2]["tool_calls"] == [{"function": {"name": "read_file", "arguments": {"path": "a.py"}}}]
    assert sent[3] == {"role": "tool", "tool_name": "read_file", "content": '{"ok": 1}'}


def test_env_var_makes_every_process_use_the_fake_script(tmp_path, monkeypatch):
    """AI_CODER_FAKE_LLM=<file> selects a FakeLLM (this is how agent subprocesses get it)."""
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"architect": ["planned"]}))
    monkeypatch.setenv(llm_client.FAKE_ENV, str(script))
    llm_client.set_backend(None)
    assert isinstance(llm_client.get_backend(), FakeLLM)
    assert chat("s", "u", "architect").text == "planned"


# ---------- cache ----------

def test_cache_hit_costs_zero_calls_and_tokens(fake_llm, isolated_llm):
    """Second identical request is served from disk: 0 calls, 0 tokens, 1 cache hit."""
    fake = fake_llm({"coder": ["first", "second"]})
    fake.cacheable = True
    miss = chat("s", "u", "coder")
    hit = chat("s", "u", "coder")
    assert (miss.text, miss.usage.calls) == ("first", 1)
    assert hit.text == "first"
    assert hit.usage == Usage(cache_hits=1)
    assert len(fake.requests) == 1
    assert len(list(isolated_llm.glob("*.json"))) == 1


def test_cache_key_depends_on_agent_and_input_and_can_be_bypassed(fake_llm):
    """Different agent or prompt misses the cache; use_cache=False always calls the backend."""
    fake = fake_llm({"*": ["r"]})
    fake.cacheable = True
    chat("s", "u", "coder")
    chat("s", "u", "tester")
    chat("s", "other", "coder")
    chat("s", "u", "coder", use_cache=False)
    assert len(fake.requests) == 4


def test_fake_is_not_cached_by_default(fake_llm, isolated_llm):
    """Scripted replies are never shadowed by cached ones unless a test opts in."""
    fake_llm({"coder": ["a", "b"]})
    assert [chat("s", "u", "coder").text for _ in range(2)] == ["a", "b"]
    assert not isolated_llm.exists()


# ---------- OllamaBackend against a mock HTTP server ----------

def _backend(handler):
    """Build an OllamaBackend whose HTTP calls go to `handler` instead of the network.

    Args:
        handler: function(httpx.Request) -> httpx.Response.

    Returns:
        The backend.
    """
    return OllamaBackend("http://ollama.test", transport=httpx.MockTransport(handler))


def _call(backend, **overrides):
    """Call backend.complete with sensible defaults.

    Args:
        backend: the backend under test.
        **overrides: arguments to change.

    Returns:
        The ChatResult.
    """
    args = dict(agent_name="coder", model="m:7b", messages=[{"role": "user", "content": "hi"}],
                temperature=0.2, max_tokens=99, json_mode=False, tools=None)
    args.update(overrides)
    return backend.complete(**args)


def test_ollama_payload_and_usage_parsing():
    """The request carries model/options/format/tools; usage comes from the eval counts."""
    seen = {}

    def handler(request):
        """Record the request and answer like Ollama."""
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "{}"},
                                         "prompt_eval_count": 12, "eval_count": 3})

    tools = [{"type": "function", "function": {"name": "read_file"}}]
    reply = _call(_backend(handler), json_mode=True, tools=tools)
    assert seen["model"] == "m:7b" and seen["stream"] is False and seen["format"] == "json"
    assert seen["options"] == {"temperature": 0.2, "num_predict": 99, "num_ctx": 8192} and seen["tools"] == tools
    assert reply == ChatResult("{}", [], Usage(calls=1, prompt_tokens=12, completion_tokens=3))


def test_ollama_missing_counts_default_to_zero_and_tool_args_are_parsed():
    """Absent prompt_eval_count (cached prompt) counts 0; string tool arguments become dicts."""
    def handler(request):
        """Answer with a tool call whose arguments are a JSON string and no prompt count."""
        return httpx.Response(200, json={"message": {"content": "", "tool_calls": [
            {"function": {"name": "run_pytest", "arguments": '{"test_ids": ["t1"]}'}}]}, "eval_count": 5})

    reply = _call(_backend(handler))
    assert reply.usage == Usage(calls=1, prompt_tokens=0, completion_tokens=5)
    assert reply.tool_calls == [{"name": "run_pytest", "arguments": {"test_ids": ["t1"]}}]


def test_ollama_errors_raise_llm_error():
    """Unreachable server and HTTP errors both raise LLMError with a useful message."""
    def down(request):
        """Simulate a refused connection."""
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMError, match="ollama serve"):
        _call(_backend(down))
    with pytest.raises(LLMError, match="HTTP 404"):
        _call(_backend(lambda r: httpx.Response(404, text="model not found")))
