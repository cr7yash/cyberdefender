# Author: Yash Srivastava (90811621)
# File: tests/test_config.py — tests for per-agent config lookups
"""Tests for common/config.py."""
from common import config


def test_repo_config_has_per_agent_models_with_default():
    """Listed agents get their own model; unlisted agents fall back to `default`."""
    cfg = config.load_config()
    assert config.model_for("debugger") == cfg["models"]["debugger"]
    assert config.model_for("some_unlisted_agent") == cfg["models"]["default"]
    assert config.max_tokens_for("coder") == cfg["max_tokens"]["coder"]
    assert config.max_tokens_for("some_unlisted_agent") == cfg["max_tokens"]["default"]


def test_config_env_var_points_to_another_file(tmp_path, monkeypatch):
    """AI_CODER_CONFIG makes every lookup read the given file."""
    alt = tmp_path / "alt.yaml"
    alt.write_text("models: {default: tiny:1b}\nmax_tokens: {default: 64}\n")
    monkeypatch.setenv(config.CONFIG_ENV, str(alt))
    assert config.model_for("coder") == "tiny:1b"
    assert config.max_tokens_for("coder") == 64
