# Author: Yash Srivastava (90811621)
# File: common/config.py — loads config.yaml and answers per-agent settings lookups
"""Project configuration.

`config.yaml` at the repo root is the single place for model names, token caps, pipeline limits
and cache settings. Set the environment variable ``AI_CODER_CONFIG`` to use a different file.
"""
from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_ENV = "AI_CODER_CONFIG"


@functools.lru_cache(maxsize=None)
def _load(path: str) -> dict[str, Any]:
    """Read and parse one YAML config file (cached per path).

    Args:
        path: absolute path of the YAML file.

    Returns:
        The parsed mapping, or an empty dict for an empty file.
    """
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config() -> dict[str, Any]:
    """Return the active configuration.

    Returns:
        The parsed config from ``$AI_CODER_CONFIG`` if set, else ``<repo>/config.yaml``.
    """
    return _load(str(Path(os.environ.get(CONFIG_ENV) or REPO_ROOT / "config.yaml").resolve()))


def _per_agent(section: str, agent: str) -> Any:
    """Look up a per-agent value, falling back to the section's ``default`` entry.

    Args:
        section: top-level config key holding an agent -> value mapping (e.g. ``models``).
        agent: agent name (e.g. ``coder``).

    Returns:
        The agent's value, or the section default.
    """
    values = load_config().get(section, {})
    return values.get(agent, values["default"])


def model_for(agent: str) -> str:
    """Return the Ollama model name an agent should use.

    Args:
        agent: agent name (e.g. ``debugger``).

    Returns:
        The model tag, e.g. ``qwen2.5-coder:7b``.
    """
    return _per_agent("models", agent)


def max_tokens_for(agent: str) -> int:
    """Return the completion token cap for an agent.

    Args:
        agent: agent name (e.g. ``coder``).

    Returns:
        Maximum number of tokens the model may generate in one call.
    """
    return int(_per_agent("max_tokens", agent))
