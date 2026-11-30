"""Prompt key bindings and vi mode (keybindings.py, /vim, /keys). Offline."""
import json

from prompt_toolkit.enums import EditingMode

from vesper import keybindings, tui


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
