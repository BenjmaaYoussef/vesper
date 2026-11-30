"""Prompt key bindings and vi mode (keybindings.py, /vim, /keys). Offline."""
import json

import pytest
from prompt_toolkit.application.current import create_app_session
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from vesper import keybindings, tui


@pytest.fixture(autouse=True)
def no_console():
    """A prompt without a real terminal (Windows CI has no console to attach to)."""
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        yield


def test_defaults_and_the_users_file(tmp_path):
    bindings, problems = keybindings.load()
    assert bindings["newline"] == [("escape", "enter"), ("c-j",)] and bindings["clear"] == [] and problems == []
    assert keybindings.load(vi=True)[0]["newline"] == [("c-j",)]  # Escape leaves insert mode in vi
    keybindings.path().parent.mkdir(parents=True, exist_ok=True)
    keybindings.path().write_text(json.dumps({"clear": "c-u", "resume": [], "transcript": "nonsense-key", "fly": "c-f"}))
    bindings, problems = keybindings.load()
    assert bindings["clear"] == [("c-u",)] and bindings["resume"] == [] and bindings["transcript"] == []
    assert any("nonsense-key" in p for p in problems) and any("fly: no such action" in p for p in problems)
    assert ("resume", "off", "open the list of earlier conversations") in keybindings.describe(bindings)
    keybindings.path().write_text("{not json")
    assert "was not read" in keybindings.load()[1][0]


def test_vim_switches_the_prompt_and_is_saved(tmp_path, monkeypatch, capsys):
    saved = {}
    monkeypatch.setenv("VESPER_FAKE_LLM", "1")
    monkeypatch.setattr(tui, "save_config", saved.update)
    app = tui.App(tmp_path, "ask", {"editing_mode": "vi"}, None)
    prompt = app.prompt_session = app.make_prompt()
    assert prompt.editing_mode == EditingMode.VI
    app.vim("off")
    assert prompt.editing_mode == EditingMode.EMACS and saved == {"editing_mode": "emacs"} and not app.vi_mode
    app.vim("")
    assert prompt.editing_mode == EditingMode.VI and saved == {"editing_mode": "vi"}
    app.keys()
    assert "newline" in capsys.readouterr().out


def test_the_toolbar_shows_the_vi_state(tmp_path, monkeypatch):
    import prompt_toolkit.application as pta
    from prompt_toolkit.key_binding.vi_state import InputMode, ViState

    monkeypatch.setattr(tui, "save_config", lambda patch: None)
    app = tui.App(tmp_path, "ask", {"editing_mode": "vi"}, None)
    prompt = app.make_prompt()
    fake = type("A", (), {"vi_state": ViState(), "output": type("O", (), {"get_size": lambda self: type("S", (), {"columns": 120})()})()})()
    monkeypatch.setattr(pta, "get_app", lambda: fake)
    text = lambda: "".join(t for _, t in prompt.bottom_toolbar())  # noqa: E731
    fake.vi_state.input_mode = InputMode.INSERT
    assert "INSERT" in text()
    fake.vi_state.input_mode = InputMode.NAVIGATION
    assert "NORMAL" in text()
    app.vi_mode = False
    assert "NORMAL" not in text() and "INSERT" not in text()
