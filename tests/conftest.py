"""Shared fixtures: a throwaway home folder, fake models, and a reloaded server module."""

import importlib
import json
import os
import tempfile

# Before anything imports vesper: never read, migrate or write the real ~/.vesper.
os.environ["VESPER_HOME"] = tempfile.mkdtemp(prefix="vesper-tests-")
os.environ["VESPER_NO_BG_QUERY"] = "1"
os.environ["VESPER_SANDBOX"] = "off"  # tests that want the sandbox turn it on per workspace  # never write escape codes to the terminal running the tests
# The agent's tools expand `~`. Point it at a throwaway folder so no test can touch the real home.
os.environ["HOME"] = os.environ["USERPROFILE"] = tempfile.mkdtemp(prefix="vesper-tests-home-")

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel

ANSWER = "Hello from the test model."


@pytest.fixture(autouse=True)
def _restore_environ():
    """save_user_settings writes keys into os.environ; keep tests independent."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VESPER_HOME", str(tmp_path))
    monkeypatch.delenv("VESPER_FAKE_LLM", raising=False)
    (tmp_path / "config.json").write_text(json.dumps({"provider": "ollama"}))
    return tmp_path


@pytest.fixture
def server(home):
    """The server module, reloaded so its paths point at the temp home."""
    from vesper import providers, server

    importlib.reload(providers)
    importlib.reload(server)
    return server


@pytest.fixture
def make_client(server):
    def make(token="t0k", allowed_hosts=None, base_url="http://testserver", engine=None):
        if engine is None:
            engine = server.Engine()
            engine._llm = FakeListChatModel(responses=[ANSWER])
            engine._llm_key = (engine.settings["provider"], engine.settings["model"], engine.settings["thinking"])
        app = server.create_app(token, engine, allowed_hosts=allowed_hosts)
        c = TestClient(app, base_url=base_url)
        c.headers["X-Token"] = token
        return c

    return make


@pytest.fixture
def client(make_client):
    return make_client()
