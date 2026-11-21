# Author: Yash Srivastava (90811621)
# File: tests/conftest.py — shared pytest fixtures for our own test suite
"""Fixtures that keep every test isolated from the real cache and the real LLM."""
import pytest

from common import llm_client
from servers.paths import OUTPUT_ENV


@pytest.fixture(autouse=True)
def isolated_llm(tmp_path, monkeypatch):
    """Point the LLM cache at a temp folder and reset the backend around every test.

    Args:
        tmp_path: pytest's per-test temp folder.
        monkeypatch: pytest's env/attribute patcher.

    Yields:
        The temp cache folder.
    """
    cache = tmp_path / "llm-cache"
    monkeypatch.setenv(llm_client.CACHE_ENV, str(cache))
    monkeypatch.delenv(llm_client.FAKE_ENV, raising=False)
    llm_client.set_backend(None)
    yield cache
    llm_client.set_backend(None)


@pytest.fixture(autouse=True)
def output_dir(tmp_path, monkeypatch):
    """Point the run output root at a temp folder (server subprocesses inherit it via AI_CODER_*).

    Args:
        tmp_path: pytest's per-test temp folder.
        monkeypatch: pytest's env patcher.

    Returns:
        The temp output root.
    """
    root = tmp_path / "output"
    root.mkdir()
    monkeypatch.setenv(OUTPUT_ENV, str(root))
    return root


@pytest.fixture
def fake_llm():
    """Give tests a helper that installs a scripted FakeLLM as the active backend.

    Returns:
        A function ``install(script) -> FakeLLM`` that sets and returns the fake.
    """
    def install(script=None):
        """Create a FakeLLM from a script and make it the active backend.

        Args:
            script: agent name -> list of replies.

        Returns:
            The installed FakeLLM.
        """
        fake = llm_client.FakeLLM(script)
        llm_client.set_backend(fake)
        return fake
    return install
