"""Sandboxed commands (sandbox.py, Workspace.run_command). The real sandbox runs where the OS has one."""
import sys
from pathlib import Path

import pytest

from vesper import sandbox as sb
from vesper.workspace import Workspace

HAVE_SANDBOX = sb.kind() is not None
real = pytest.mark.skipif(not HAVE_SANDBOX, reason="no Seatbelt or working bubblewrap here")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the sandbox is for macOS and Linux")
SERVE_AND_CONNECT = ("import socket, threading; s = socket.create_server(('127.0.0.1', 0)); "
                     "threading.Thread(target=lambda: s.accept()[0].sendall(b'hello'), daemon=True).start(); "
                     "print(socket.create_connection(s.getsockname()).recv(5))")


def run(ws, command, **kw):
    return next(t for t in ws.tools() if t.name == "run_command").invoke({"command": command, **kw})


def test_auto_edit_runs_unlisted_commands_in_the_sandbox_without_asking(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(sb, "kind", lambda: "seatbelt")
    monkeypatch.setattr(sb, "wrap", lambda command, root: ["/bin/sh", "-c", f"echo boxed; {command}"])
    asked = []
    ws = Workspace(tmp_path, mode="auto-edit", approve=lambda a: asked.append(a) or "yes", sandbox=True,
                   on_auto=seen.append)
    assert run(ws, "echo hi") == "exit code 0\nboxed\nhi" and asked == [] and seen[0]["sandboxed"]
    assert "boxed" not in run(ws, "echo out", sandbox=False) and len(asked) == 1  # outside: asks
    assert "boxed" not in run(ws, "dd if=/dev/zero of=/dev/null count=0") and len(asked) == 2  # dangerous: always asks
    ws.mode = "ask"
    run(ws, "echo again")
    assert len(asked) == 3  # only auto-edit uses the sandbox
    ws.mode, ws.sandbox = "auto-edit", False
    run(ws, "echo off")
    assert len(asked) == 4


def test_the_note_only_follows_failures_that_look_like_the_sandbox():
    assert "sandbox=false" in sb.note(1, "touch: /Users/x/a: Operation not permitted")
    assert "sandbox=false" in sb.note(6, "curl: (6) Could not resolve host: example.com")
    assert sb.note(1, "AssertionError: 2 != 3") == "" and sb.note(0, "Operation not permitted") == ""


def test_the_seatbelt_profile_lists_only_the_project_and_temp_folders(tmp_path):
    profile = sb.seatbelt_profile(tmp_path)
    assert f'(subpath "{tmp_path.resolve()}")' in profile and "(deny file-write*)" in profile
    assert '(local ip "localhost:*")' not in profile.split("(allow network-inbound")[0]


@real
def test_the_real_sandbox_keeps_writes_and_the_network_in(tmp_path):
    outside = Path(__file__).parent  # not a temp folder, which the sandbox may write
    project = tmp_path / "project"
    project.mkdir()
    ws = Workspace(project, mode="auto-edit", sandbox=True)
    assert run(ws, "echo ok > inside.txt && cat inside.txt").endswith("ok")
    blocked = run(ws, f"echo x > '{outside}/nope.txt'")
    assert not (outside / "nope.txt").exists() and "sandbox=false" in blocked
    assert "b'hello'" in run(ws, f'python3 -c "{SERVE_AND_CONNECT}"')  # localhost inside the sandbox works
    away = run(ws, "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 80), timeout=5); print('OPEN')\"")
    assert away.startswith("exit code 1") and "\nOPEN" not in away
