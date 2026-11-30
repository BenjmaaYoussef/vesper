"""Keys of the terminal prompt, and the user's own choices in `~/.vesper/keybindings.json`.

The file maps an action to a key or a list of keys, in prompt_toolkit's names, with a space
between the keys of a sequence:

    {"cycle_mode": "s-tab", "newline": ["c-j", "escape enter"], "resume": "c-r"}

An action left out keeps its default; an empty list turns it off. Unknown actions and keys
prompt_toolkit does not know are reported once and skipped. Vi mode (`/vim`) drops the
default "escape enter" newline, since Escape leaves insert mode there.
"""
from __future__ import annotations

import json
from pathlib import Path

ACTIONS = {
    "cycle_mode": ("s-tab", "switch between ask, auto-edit, yolo and plan"),
    "resume": ("c-r", "open the list of earlier conversations"),
    "transcript": ("c-o", "transcript view on or off"),
    "newline": (["escape enter", "c-j"], "new line in the message"),
    "clear": ([], "clear the message being typed"),
}


def path() -> Path:
    from vesper.onboarding import home

    return home() / "keybindings.json"


def _valid(sequence: tuple[str, ...]) -> bool:
    from prompt_toolkit.key_binding.key_bindings import _parse_key

    try:
        for key in sequence:
            _parse_key(key)  # knows the aliases too ("enter", "tab", "backspace")
    except ValueError:
        return False
    return bool(sequence)


def load(vi: bool = False) -> tuple[dict[str, list[tuple[str, ...]]], list[str]]:
    """({action: [key sequence, ...]}, problems with the file)."""
    chosen: dict = {}
    problems: list[str] = []
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("it must be a JSON object")
        chosen = data
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        problems.append(f"{path()} was not read: {exc}")
    out: dict[str, list[tuple[str, ...]]] = {}
    for action, (default, _about) in ACTIONS.items():
        value = chosen.get(action, default)
        keys = [value] if isinstance(value, str) else value if isinstance(value, list) else None
        if keys is None:
            problems.append(f"{action}: give a key or a list of keys")
            keys = default if isinstance(default, list) else [default]
        if vi and action == "newline" and action not in chosen:
            keys = [k for k in keys if not k.startswith("escape")]
        out[action] = []
        for key in keys:
            seq = tuple(str(key).split())
            if _valid(seq):
                out[action].append(seq)
            else:
                problems.append(f"{action}: {key!r} is not a key prompt_toolkit knows")
    for action in chosen:
        if action not in ACTIONS:
            problems.append(f"{action}: no such action (there are {', '.join(ACTIONS)})")
    return out, problems


def describe(bindings: dict[str, list[tuple[str, ...]]]) -> list[tuple[str, str, str]]:
    """[(action, keys as text, what it does)] for /keys."""
    return [(a, ", ".join(" ".join(s) for s in bindings.get(a, [])) or "off", about)
            for a, (_d, about) in ACTIONS.items()]
