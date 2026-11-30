"""Run shell commands inside an operating system sandbox.

In `auto-edit` mode a command that no allow rule covers runs in a sandbox instead of asking:
it can read everything but write only in the project folder and the temp folders, and it has
no network except this computer (localhost), so tests and builds work while nothing outside
the project changes. When a command needs more, it fails in the sandbox and the agent can run
it again with `sandbox=false`, which asks the user as before.

macOS uses Seatbelt (`sandbox-exec`, part of the system); Linux uses bubblewrap (`bwrap`) when
it is installed. Elsewhere, or with `"sandbox": false` in config.json, commands ask as before.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SEATBELT = "/usr/bin/sandbox-exec"
# Words in a failed command's output that point at the sandbox, not at the command itself.
DENIED_HINTS = ("operation not permitted", "read-only file system", "permission denied",
                "could not resolve host", "name or service not known", "temporary failure in name resolution",
                "network is unreachable", "couldn't connect to server", "nodename nor servname", "getaddrinfo", "enotfound", "eai_again")


def enabled() -> bool:
    from vesper.onboarding import load_config

    if os.environ.get("VESPER_SANDBOX", "").lower() in ("0", "off", "false", "no"):
        return False
    return load_config().get("sandbox", True) is not False and kind() is not None


@functools.lru_cache(maxsize=1)
def kind() -> str | None:
    """"seatbelt", "bubblewrap", or None when this computer has no sandbox Vesper can use."""
    if sys.platform == "darwin" and os.path.exists(SEATBELT):
        return "seatbelt"
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        try:  # bwrap can be installed but blocked (no user namespaces in some containers)
            ok = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-net", "true"],
                                capture_output=True, timeout=10, check=False).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        return "bubblewrap" if ok else None
    return None


def writable(root: Path) -> list[str]:
    """Folders a sandboxed command may write: the project and the temp folders."""
    places = {str(Path(root).resolve()), os.path.realpath(tempfile.gettempdir())}
    if sys.platform == "darwin":
        places |= {"/private/tmp", "/private/var/tmp"}
    else:
        places |= {"/tmp", "/var/tmp"}
    return sorted(p for p in places if os.path.isdir(p))


def _quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def seatbelt_profile(root: Path) -> str:
    folders = " ".join(f"(subpath {_quote(p)})" for p in writable(root))
    return f"""(version 1)
(allow default)
(deny file-write*)
(allow file-write* {folders}
  (literal "/dev/null") (literal "/dev/zero") (literal "/dev/dtracehelper")
  (regex #"^/dev/tty") (regex #"^/dev/fd/") (regex #"^/dev/ptmx$"))
(deny network*)
(allow network-bind (local ip "*:*"))
(allow network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(allow network* (remote unix-socket) (local unix-socket))
"""
# Not `(allow network* (local ip "localhost:*"))`: Seatbelt then lets every outgoing connection through.


def wrap(command: str, root: Path) -> list[str]:
    """The argument list that runs `command` with /bin/sh inside the sandbox."""
    which = kind()
    if which == "seatbelt":
        return [SEATBELT, "-p", seatbelt_profile(root), "/bin/sh", "-c", command]
    if which == "bubblewrap":
        args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net", "--die-with-parent"]
        for folder in writable(root):
            args += ["--bind", folder, folder]
        return args + ["--chdir", str(Path(root).resolve()), "/bin/sh", "-c", command]
    raise RuntimeError("no sandbox on this computer")


def note(code: int | None, output: str) -> str:
    """What to add after a sandboxed command's output, so the agent knows its options."""
    if code in (0, None):
        return ""
    low = output.lower()
    if any(h in low for h in DENIED_HINTS):
        return ("\n[This ran in a sandbox: it can write only in the project and temp folders and has no internet. "
                "If the failure comes from that, run the same command again with sandbox=false; the user will be asked.]")
    return ""
