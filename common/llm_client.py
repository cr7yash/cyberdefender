# Author: Yash Srivastava (90811621)
# File: common/llm_client.py — the only way our code talks to an LLM (Ollama, cache, FakeLLM)
"""LLM client with usage tracking and a response cache.

Every agent calls :func:`chat`. It picks the model and token cap for the agent from config.yaml,
serves repeated requests from the cache in ``.cache/`` (0 calls, 0 tokens, 1 cache hit), and
returns the reply together with its :class:`~common.schemas.Usage`.

Backends:

* :class:`OllamaBackend` — the real local model, via ``POST /api/chat``.
* :class:`FakeLLM` — scripted replies for tests. Set ``AI_CODER_FAKE_LLM=<script.json>`` to make
  every process (including agent MCP servers started as subprocesses) use it, or call
  :func:`set_backend` inside one process.

Tool calling (used by the debugger's tool loop)::

    tools = [{"type": "function", "function": {"name": "read_file", "description": "...",
              "parameters": {"type": "object", "properties": {...}, "required": [...]}}}]
    history = [{"role": "user", "content": task}]
    reply = chat(SYSTEM, "", "debugger", tools=tools, messages=history)
    history.append(reply.as_message())
    for call in reply.tool_calls:            # each: {"name": str, "arguments": dict}
        history.append(tool_message(call["name"], run_the_tool(call)))
    reply = chat(SYSTEM, "", "debugger", tools=tools, messages=history)   # next step
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from common.config import REPO_ROOT, load_config, max_tokens_for, model_for
from common.schemas import Usage

FAKE_ENV = "AI_CODER_FAKE_LLM"
CACHE_ENV = "AI_CODER_CACHE_DIR"


class LLMError(RuntimeError):
    """Raised when the LLM backend cannot answer (server down, HTTP error, bad reply)."""


class ChatResult(NamedTuple):
    """One LLM reply.

    Attributes:
        text: the assistant's text (JSON text when ``json_mode`` was on).
        tool_calls: tools the model asked to call, each ``{"name": str, "arguments": dict}``.
        usage: usage of this call (``cache_hits=1`` and zero tokens when served from cache).
    """

    text: str
    tool_calls: list[dict[str, Any]]
    usage: Usage

    def as_message(self) -> dict[str, Any]:
        """Return this reply as an assistant message to append to a tool-loop history.

        Returns:
            An Ollama chat message dict with ``role``, ``content`` and any ``tool_calls``.
        """
        message: dict[str, Any] = {"role": "assistant", "content": self.text}
        if self.tool_calls:
            message["tool_calls"] = [
                {"function": {"name": c["name"], "arguments": c["arguments"]}} for c in self.tool_calls
            ]
        return message


def tool_message(name: str, content: Any) -> dict[str, Any]:
    """Build the message that hands a tool's result back to the model.

    Args:
        name: the tool that was called.
        content: the tool's result; non-strings are JSON-encoded.

    Returns:
        An Ollama chat message dict with role ``tool``.
    """
    text = content if isinstance(content, str) else json.dumps(content)
    return {"role": "tool", "tool_name": name, "content": text}


def _parse_arguments(raw: Any) -> dict[str, Any]:
    """Normalise tool-call arguments to a dict.

    Args:
        raw: arguments as Ollama sent them (usually a dict, sometimes a JSON string).

    Returns:
        The arguments as a dict; unparseable input becomes ``{}``.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


class OllamaBackend:
    """Calls a local Ollama server's ``/api/chat`` endpoint."""

    cacheable = True

    def __init__(self, url: str, timeout_s: float = 600, keep_alive: str = "30m", num_ctx: int = 8192,
                 transport: httpx.BaseTransport | None = None):
        """Create a backend.

        Args:
            url: Ollama base URL, e.g. ``http://localhost:11434``.
            timeout_s: seconds to wait for one reply.
            keep_alive: how long Ollama keeps the model loaded after a call.
            num_ctx: context window in tokens (prompt + reply). Ollama's default (4096) silently
                drops the start of longer prompts, so it is always set explicitly.
            transport: optional httpx transport (tests pass a mock).
        """
        self.url = url.rstrip("/")
        self.keep_alive = keep_alive
        self.num_ctx = num_ctx
        self._http = httpx.Client(timeout=timeout_s, transport=transport)

    @classmethod
    def from_config(cls) -> OllamaBackend:
        """Create a backend from the ``ollama`` section of config.yaml.

        Returns:
            A configured OllamaBackend.
        """
        cfg = load_config().get("ollama", {})
        return cls(cfg.get("url", "http://localhost:11434"), cfg.get("timeout_s", 600),
                   cfg.get("keep_alive", "30m"), cfg.get("num_ctx", 8192))

    def complete(self, *, agent_name: str, model: str, messages: list[dict[str, Any]],
                 temperature: float, max_tokens: int, json_mode: bool,
                 tools: list[dict[str, Any]] | None) -> ChatResult:
        """Send one chat request to Ollama.

        Args:
            agent_name: calling agent (unused here; part of the backend interface).
            model: Ollama model tag.
            messages: full chat history including the system message.
            temperature: sampling temperature.
            max_tokens: completion cap (Ollama ``num_predict``).
            json_mode: ask Ollama to return valid JSON.
            tools: tool definitions the model may call, or None.

        Returns:
            The reply with ``Usage(calls=1, ...)``. Token counts default to 0 when Ollama
            leaves them out (it can omit ``prompt_eval_count`` when the prompt was cached).

        Raises:
            LLMError: if Ollama is unreachable or returns an error.
        """
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": temperature, "num_predict": max_tokens, "num_ctx": self.num_ctx},
        }
        if json_mode:
            payload["format"] = "json"
        if tools:
            payload["tools"] = tools
        try:
            response = self._http.post(f"{self.url}/api/chat", json=payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"Cannot reach Ollama at {self.url} ({exc}). Is `ollama serve` running?") from exc
        if response.status_code != 200:
            raise LLMError(f"Ollama returned HTTP {response.status_code}: {response.text[:300]}")
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError(f"Ollama returned a non-JSON body: {response.text[:300]}") from exc
        message = data.get("message") or {}
        tool_calls = [
            {"name": tc.get("function", {}).get("name", ""),
             "arguments": _parse_arguments(tc.get("function", {}).get("arguments"))}
            for tc in message.get("tool_calls") or []
        ]
        usage = Usage(calls=1, prompt_tokens=data.get("prompt_eval_count") or 0,
                      completion_tokens=data.get("eval_count") or 0)
        return ChatResult(message.get("content") or "", tool_calls, usage)


class FakeLLM:
    """Scripted stand-in for Ollama, so tests run without a model.

    The script maps an agent name to a list of replies. Each call pops the next reply for that
    agent; the last reply repeats once the list runs out. Key ``"*"`` covers agents not listed.
    A reply is either a string (the text) or ``{"text": str | JSON-able, "tool_calls": [...]}``.

    Example script file (``AI_CODER_FAKE_LLM=script.json``)::

        {"requirements": [{"text": {"app_name": "Demo", "features": []}}],
         "debugger": [{"tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]},
                      "done"]}

    Usage is estimated at ~4 characters per token so usage aggregation can be tested.
    """

    cacheable = False  # scripted replies must not be shadowed by cached ones

    def __init__(self, script: dict[str, list[Any]] | None = None):
        """Create a fake.

        Args:
            script: agent name -> list of replies (see class docstring).
        """
        self._script = {agent: list(replies) for agent, replies in (script or {}).items()}
        self.requests: list[dict[str, Any]] = []

    @classmethod
    def from_file(cls, path: str | Path) -> FakeLLM:
        """Load a fake from a JSON script file.

        Args:
            path: path of the JSON script.

        Returns:
            A FakeLLM with that script.
        """
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def _next_reply(self, agent_name: str) -> Any:
        """Pop the next scripted reply for an agent (the last one repeats).

        Args:
            agent_name: the calling agent.

        Returns:
            The raw scripted reply, or ``""`` when nothing is scripted.
        """
        replies = self._script.get(agent_name) or self._script.get("*")
        if not replies:
            return ""
        return replies.pop(0) if len(replies) > 1 else replies[0]

    def complete(self, *, agent_name: str, model: str, messages: list[dict[str, Any]],
                 temperature: float, max_tokens: int, json_mode: bool,
                 tools: list[dict[str, Any]] | None) -> ChatResult:
        """Return the next scripted reply and record the request.

        Args:
            agent_name: calling agent; selects the script entry.
            model: model tag (recorded only).
            messages: chat history (recorded, and used for the token estimate).
            temperature: recorded only.
            max_tokens: recorded only.
            json_mode: recorded only.
            tools: recorded only.

        Returns:
            The scripted reply with an estimated ``Usage(calls=1, ...)``.
        """
        self.requests.append({"agent_name": agent_name, "model": model, "messages": messages,
                              "temperature": temperature, "max_tokens": max_tokens,
                              "json_mode": json_mode, "tools": tools})
        reply = self._next_reply(agent_name)
        if isinstance(reply, dict):
            text = reply.get("text", "")
            tool_calls = [{"name": c["name"], "arguments": c.get("arguments", {})}
                          for c in reply.get("tool_calls", [])]
        else:
            text, tool_calls = reply, []
        if not isinstance(text, str):
            text = json.dumps(text)
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        usage = Usage(calls=1, prompt_tokens=prompt_chars // 4 + 1, completion_tokens=len(text) // 4 + 1)
        return ChatResult(text, tool_calls, usage)


_backend: OllamaBackend | FakeLLM | None = None


def get_backend() -> OllamaBackend | FakeLLM:
    """Return the process-wide backend, creating it on first use.

    Returns:
        A FakeLLM if ``$AI_CODER_FAKE_LLM`` names a script file, else an OllamaBackend from config.
    """
    global _backend
    if _backend is None:
        script = os.environ.get(FAKE_ENV)
        _backend = FakeLLM.from_file(script) if script else OllamaBackend.from_config()
    return _backend


def set_backend(backend: OllamaBackend | FakeLLM | None) -> None:
    """Replace the process-wide backend (tests use this; None resets to the default).

    Args:
        backend: the backend to use, or None to rebuild from env/config on next use.
    """
    global _backend
    _backend = backend


def _cache_dir() -> Path | None:
    """Return the cache folder, or None when caching is disabled in config.

    Returns:
        ``$AI_CODER_CACHE_DIR`` if set, else ``cache.dir`` from config (relative to the repo root).
    """
    cfg = load_config().get("cache", {})
    if not cfg.get("enabled", True):
        return None
    path = Path(os.environ.get(CACHE_ENV) or cfg.get("dir", ".cache"))
    return path if path.is_absolute() else REPO_ROOT / path


def _cache_get(key: str) -> dict[str, Any] | None:
    """Read a cached reply.

    Args:
        key: sha256 cache key.

    Returns:
        ``{"text": ..., "tool_calls": [...]}``, or None on a miss or an unreadable entry.
    """
    folder = _cache_dir()
    if folder is None:
        return None
    try:
        return json.loads((folder / f"{key}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _cache_put(key: str, result: ChatResult) -> None:
    """Store a reply in the cache (atomic write, so parallel agent processes never read half a file).

    Args:
        key: sha256 cache key.
        result: the reply to store.
    """
    folder = _cache_dir()
    if folder is None:
        return
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{key}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps({"text": result.text, "tool_calls": result.tool_calls}), encoding="utf-8")
    tmp.replace(folder / f"{key}.json")


def chat(system: str, user: str, agent_name: str, *, json_mode: bool = False,
         tools: list[dict[str, Any]] | None = None, messages: list[dict[str, Any]] | None = None,
         use_cache: bool = True) -> ChatResult:
    """Ask the LLM on behalf of an agent and return the reply with its usage.

    Args:
        system: system prompt (keep it short).
        user: the user message. Ignored when ``messages`` is given.
        agent_name: calling agent; selects model and token cap from config.yaml and keys the cache.
        json_mode: ask the model for valid JSON.
        tools: Ollama tool definitions the model may call (see module docstring).
        messages: full history after the system prompt, for multi-step tool loops.
        use_cache: serve and store the reply in the cache (when the backend allows it).

    Returns:
        A ChatResult. Each real call has ``usage.calls == 1``; a cache hit has
        ``usage.cache_hits == 1`` and zero calls and tokens.

    Raises:
        LLMError: if the backend fails.
    """
    backend = get_backend()
    history = [{"role": "system", "content": system}]
    history += messages if messages is not None else [{"role": "user", "content": user}]
    request = {
        "agent_name": agent_name,
        "model": model_for(agent_name),
        "messages": history,
        "temperature": float(load_config().get("temperature", 0.2)),
        "max_tokens": max_tokens_for(agent_name),
        "json_mode": json_mode,
        "tools": tools,
    }
    caching = use_cache and backend.cacheable
    key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest() if caching else ""
    if caching and (hit := _cache_get(key)) is not None:
        return ChatResult(hit["text"], hit["tool_calls"], Usage(cache_hits=1))
    result = backend.complete(**request)
    if caching:
        _cache_put(key, result)
    return result
