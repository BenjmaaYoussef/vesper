"""Scheduled recipes: a saved prompt that runs in a folder on a schedule.

    vesper schedule add standup -C ~/code/app --at "weekdays 09:00" "Summarize yesterday's commits"
    vesper schedule list

Recipes live in `~/.vesper/schedules.json`. One login job (launchd on macOS, a systemd user
timer on Linux) runs `vesper schedule tick` every minute; the tick starts each recipe that
is due as its own `vesper schedule run NAME` process, which runs the one-shot path
(`vesper --json PROMPT`) with a time limit and records the result. Every run is saved as a
normal conversation, so `vesper sessions`, `vesper -r ID` and the desktop app show it.

When a run was missed (the computer slept), the next tick runs it once; there is no backlog.
Nobody can answer an approval in a scheduled run, so in `ask` mode (the default) edits and
commands are refused unless an allow rule matches; `auto-edit` and `yolo` are per recipe.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

LABEL = "dev.vesper.schedule"
UNIT = "vesper-schedule"
RUN_LIMIT = 30 * 60          # seconds a run may take before it is stopped
MIN_EVERY = 60
MODES = ("ask", "auto-edit", "yolo", "plan")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
EVERY = re.compile(r"^every\s+(\d+)\s*(m|min|mins|minutes?|h|hours?|d|days?)$")
TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
UNITS = {"m": 60, "h": 3600, "d": 86400}


class ScheduleError(ValueError):
    pass


def home() -> Path:
    from vesper.providers import resolve_home

    return resolve_home()


def path() -> Path:
    return home() / "schedules.json"


def log_path() -> Path:
    return home() / "schedules.log"


# ---------------------------------------------------------------- when: parse and find the due time
def parse_when(text: str) -> dict:
    """`every 30m` · `every 2h` · `hourly` · `daily 09:00` · `09:00` · `weekdays 08:30` ·
    `weekends 10:00` · `mon,thu 10:00`. Times are local."""
    words = " ".join(str(text).lower().split())
    if words == "hourly":
        words = "every 1h"
    m = EVERY.match(words)
    if m:
        seconds = int(m.group(1)) * UNITS[m.group(2)[0]]
        if seconds < MIN_EVERY:
            raise ScheduleError("The shortest interval is 1 minute.")
        return {"every": seconds}
    parts = words.split(" ")
    t = TIME.match(parts[-1])
    if not t or len(parts) > 2:
        raise ScheduleError(f"Not a schedule: {text!r}. Try: every 30m, daily 09:00, weekdays 08:30, mon,thu 10:00.")
    days_word = parts[0] if len(parts) == 2 else "daily"
    if days_word in ("daily", "everyday"):
        days = list(range(7))
    elif days_word == "weekdays":
        days = list(range(5))
    elif days_word == "weekends":
        days = [5, 6]
    else:
        names = [d[:3] for d in days_word.split(",") if d]
        if not names or any(n not in DAYS for n in names):
            raise ScheduleError(f"Unknown day in {days_word!r}. Use mon,tue,wed,thu,fri,sat,sun, weekdays or weekends.")
        days = sorted({DAYS.index(n) for n in names})
    return {"days": days, "hour": int(t.group(1)), "minute": int(t.group(2))}


def _slot(day: dt.date, spec: dict) -> float:
    return dt.datetime(day.year, day.month, day.day, spec["hour"], spec["minute"]).timestamp()


def last_slot(spec: dict, now: float) -> float | None:
    """The latest scheduled time at or before `now` (within the last week)."""
    today = dt.datetime.fromtimestamp(now).date()
    for back in range(8):
        day = today - dt.timedelta(days=back)
        if day.weekday() in spec["days"]:
            at = _slot(day, spec)
            if at <= now:
                return at
    return None


def next_time(recipe: dict, now: float) -> float:
    spec = parse_when(recipe["when"])
    if "every" in spec:
        return max(now, (recipe.get("last_run") or recipe.get("created") or now) + spec["every"])
    today = dt.datetime.fromtimestamp(now).date()
    for ahead in range(8):
        day = today + dt.timedelta(days=ahead)
        if day.weekday() in spec["days"]:
            at = _slot(day, spec)
            if at > now:
                return at
    return now


def is_due(recipe: dict, now: float) -> bool:
    """A missed slot (the computer slept through it) counts once; older ones are not run."""
    if recipe.get("paused"):
        return False
    spec = parse_when(recipe["when"])
    since = recipe.get("last_run") or recipe.get("created") or now
    if "every" in spec:
        return now - since >= spec["every"]
    slot = last_slot(spec, now)
    return slot is not None and slot > since


# ---------------------------------------------------------------- the file, under a lock
@contextlib.contextmanager
def locked():
    """Holds `schedules.lock` while the recipes are read and written."""
    from vesper.telegram import _lock, _unlock

    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "schedules.lock", "a+") as f:
        _lock(f)
        try:
            yield
        finally:
            _unlock(f)


def load() -> list[dict]:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    recipes = data.get("recipes") if isinstance(data, dict) else None
    return [r for r in recipes if isinstance(r, dict) and r.get("name")] if isinstance(recipes, list) else []


def save(recipes: list[dict]) -> None:
    home().mkdir(parents=True, exist_ok=True)
    tmp = path().with_suffix(".tmp")
    tmp.write_text(json.dumps({"recipes": recipes}, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path())


def _find(recipes: list[dict], name: str) -> dict:
    for r in recipes:
        if r["name"] == name:
            return r
    raise ScheduleError(f"No recipe named {name!r}. See: vesper schedule list")


def update(name: str, **fields) -> dict:
    with locked():
        recipes = load()
        recipe = _find(recipes, name)
        recipe.update(fields)
        save(recipes)
        return recipe


def add(name: str, prompt: str, folder: Path, when: str, mode: str = "ask", model: str | None = None,
        now: float | None = None) -> dict:
    if not NAME.match(name):
        raise ScheduleError("A name is letters, digits, dots, dashes or underscores, up to 40 characters.")
    if not prompt.strip():
        raise ScheduleError("The recipe needs a prompt.")
    folder = Path(folder).expanduser().resolve()
    if not folder.is_dir():
        raise ScheduleError(f"{folder} is not a folder.")
    if mode not in MODES:
        raise ScheduleError(f"Mode must be one of: {', '.join(MODES)}.")
    parse_when(when)
    recipe = {"name": name, "prompt": prompt.strip(), "folder": str(folder), "when": " ".join(when.split()),
              "mode": mode, "model": model or None, "paused": False, "created": now or time.time(),
              "last_run": None, "pid": None, "last": None}
    with locked():
        recipes = load()
        if any(r["name"] == name for r in recipes):
            raise ScheduleError(f"A recipe named {name!r} exists. Remove it first: vesper schedule rm {name}")
        recipes.append(recipe)
        save(recipes)
    return recipe


def remove(name: str) -> None:
    with locked():
        recipes = load()
        _find(recipes, name)
        save([r for r in recipes if r["name"] != name])


# ---------------------------------------------------------------- running
def alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    return True


def vesper_command() -> list[str]:
    """How to start Vesper again: the same Python, so a run uses the installed version."""
    return [sys.executable, "-c", "import sys; from vesper.tui import main; sys.exit(main())"]


def run(name: str, limit: int = RUN_LIMIT) -> dict:
    """Runs one recipe now and records the result."""
    with locked():
        recipes = load()
        recipe = _find(recipes, name)
        if recipe.get("pid") != os.getpid():  # started by hand, not by the tick
            if alive(recipe.get("pid")):
                raise ScheduleError(f"{name} is already running (process {recipe['pid']}).")
            recipe.update(last_run=time.time(), pid=os.getpid())
            save(recipes)
    started = time.time()
    result = _run_prompt(recipe, limit)
    result.update(at=started, seconds=round(time.time() - started, 1))
    if result.get("session"):
        with contextlib.suppress(Exception):
            from vesper.store import Store

            stamp = dt.datetime.fromtimestamp(started).strftime("%b %d %H:%M")
            Store(home() / "vesper.db").update_session(result["session"], title=f"{name} · {stamp}")
    with contextlib.suppress(ScheduleError):
        update(name, pid=None, last=result)
    return result


def _run_prompt(recipe: dict, limit: int) -> dict:
    folder = Path(recipe["folder"])
    if not folder.is_dir():
        return {"ok": False, "error": f"The folder {folder} is gone."}
    cmd = vesper_command() + ["-C", str(folder), "--mode", recipe.get("mode") or "ask", "--json"]
    if recipe.get("model"):
        cmd += ["--model", recipe["model"]]
    cmd += ["--", recipe["prompt"]]
    env = dict(os.environ, VESPER_SOURCE="schedule")
    try:
        proc = subprocess.Popen(cmd, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                start_new_session=os.name != "nt")
    except OSError as exc:
        return {"ok": False, "error": f"Could not start Vesper: {exc}"}
    try:
        out, err = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        _stop(proc)
        return {"ok": False, "error": f"Stopped after {max(1, limit // 60)} minutes."}
    final: dict = {}
    for line in out.splitlines():
        with contextlib.suppress(ValueError):
            event = json.loads(line)
            if isinstance(event, dict) and event.get("type") == "result":
                final = event
    if not final:
        tail = (err or out).strip().splitlines()[-1:] or [f"exit code {proc.returncode}"]
        return {"ok": False, "error": tail[0][:300]}
    return {"ok": bool(final.get("ok")), "session": final.get("session"), "error": final.get("error"),
            "text": (final.get("text") or "")[:400]}


def _kill(proc, sig) -> None:
    with contextlib.suppress(OSError):
        if os.name != "nt":
            os.killpg(proc.pid, sig)
        else:
            proc.kill()


def _stop(proc) -> None:
    _kill(proc, signal.SIGTERM)
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        _kill(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
        proc.wait()


def tick(now: float | None = None, spawn=None) -> list[str]:
    """Starts every recipe that is due, each as its own process. Returns their names."""
    now = time.time() if now is None else now
    spawn = spawn or _spawn
    started = []
    with locked():
        recipes = load()
        for recipe in recipes:
            if alive(recipe.get("pid")):
                continue
            try:
                due = is_due(recipe, now)
            except ScheduleError:
                continue
            if due:
                recipe["last_run"] = now  # before the start, so a slow start is never run twice
                recipe["pid"] = spawn(recipe["name"])
                started.append(recipe["name"])
        if started:
            save(recipes)
    return started


def _spawn(name: str) -> int | None:
    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as out:
        out.write(f"{dt.datetime.now():%Y-%m-%d %H:%M} start {name}\n")
        out.flush()
        proc = subprocess.Popen(vesper_command() + ["schedule", "run", name], stdin=subprocess.DEVNULL,
                                stdout=out, stderr=out, start_new_session=os.name != "nt")
    return proc.pid


# ---------------------------------------------------------------- the login job that ticks
def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def unit_dir() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def _env() -> dict[str, str]:
    """The PATH (so recipes find git, npm and the rest) and VESPER_HOME of the user who added it."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONUNBUFFERED": "1"}
    if os.environ.get("VESPER_HOME"):
        env["VESPER_HOME"] = os.environ["VESPER_HOME"]
    return env


def plist_text(args: list[str], log: Path) -> str:
    items = "\n".join(f"    <string>{html.escape(a)}</string>" for a in args)
    env = "".join(f"<key>{k}</key><string>{html.escape(v)}</string>" for k, v in _env().items())
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>
{items}
  </array>
  <key>EnvironmentVariables</key><dict>{env}</dict>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{html.escape(str(log))}</string>
  <key>StandardErrorPath</key><string>{html.escape(str(log))}</string>
</dict>
</plist>
"""


def unit_texts(args: list[str], log: Path) -> tuple[str, str]:
    cmd = " ".join(f'"{a}"' if " " in a or ";" in a else a for a in args)
    env = "\n".join(f'Environment="{k}={v}"' for k, v in _env().items())
    service = f"""[Unit]
Description=Vesper scheduled recipes

[Service]
Type=oneshot
ExecStart={cmd}
{env}
StandardOutput=append:{log}
StandardError=append:{log}
"""
    timer = """[Unit]
Description=Run Vesper's scheduled recipes every minute

[Timer]
OnCalendar=minutely
Persistent=true

[Install]
WantedBy=timers.target
"""
    return service, timer


def _sh(args: list[str]):
    return subprocess.run(args, capture_output=True, text=True, check=False)


def job_installed() -> bool:
    if sys.platform == "darwin":
        return plist_path().exists()
    return (unit_dir() / f"{UNIT}.timer").exists()


def install_job() -> str | None:
    """Starts the every-minute tick at login. Returns why it could not, or None."""
    args = vesper_command() + ["schedule", "tick"]
    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        _sh(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path())])
        plist_path().parent.mkdir(parents=True, exist_ok=True)
        plist_path().write_text(plist_text(args, log))
        done = _sh(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist_path())])
        return None if done.returncode == 0 else f"macOS did not start it: {done.stderr.strip() or done.returncode}"
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        unit_dir().mkdir(parents=True, exist_ok=True)
        service, timer = unit_texts(args, log)
        (unit_dir() / f"{UNIT}.service").write_text(service)
        (unit_dir() / f"{UNIT}.timer").write_text(timer)
        _sh(["systemctl", "--user", "daemon-reload"])
        done = _sh(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"])
        return None if done.returncode == 0 else f"systemd did not start it: {done.stderr.strip() or done.returncode}"
    return ("Schedules run by themselves on macOS and Linux. Here, run  vesper schedule tick  every minute "
            "from the system's task scheduler.")


def remove_job() -> None:
    if sys.platform == "darwin":
        _sh(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path())])
        plist_path().unlink(missing_ok=True)
    elif sys.platform.startswith("linux") and shutil.which("systemctl"):
        _sh(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"])
        for suffix in ("timer", "service"):
            (unit_dir() / f"{UNIT}.{suffix}").unlink(missing_ok=True)
        _sh(["systemctl", "--user", "daemon-reload"])


# ---------------------------------------------------------------- `vesper schedule`
def _ago(seconds: float) -> str:
    seconds = abs(seconds)
    if seconds < 90:
        return f"{int(seconds)}s"
    if seconds < 5400:
        return f"{round(seconds / 60)}m"
    if seconds < 129600:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


def describe(recipe: dict, now: float) -> dict:
    """One recipe for `list`: its next run and how the last one went."""
    try:
        upcoming = ("paused" if recipe.get("paused")
                    else dt.datetime.fromtimestamp(next_time(recipe, now)).strftime("%a %H:%M"))
    except ScheduleError as exc:
        upcoming = str(exc)
    last = recipe.get("last") or {}
    if alive(recipe.get("pid")):
        state = "running"
    elif not last:
        state = "not run yet"
    elif last.get("ok"):
        state = f"ok {_ago(now - last.get('at', now))} ago"
    else:
        state = f"failed {_ago(now - last.get('at', now))} ago: {last.get('error') or 'unknown error'}"
    return {"name": recipe["name"], "when": recipe["when"], "mode": recipe.get("mode", "ask"),
            "folder": recipe["folder"], "next": upcoming, "last": state, "session": last.get("session"),
            "prompt": recipe["prompt"]}


USAGE = """usage: vesper schedule add NAME (--at WHEN | --every N) [-C DIR] [--mode MODE] [--model P/M] PROMPT
       vesper schedule list [--json]
       vesper schedule run NAME          run it now
       vesper schedule pause|resume NAME
       vesper schedule rm NAME

--at takes local times: daily 09:00 · weekdays 08:30 · weekends 10:00 · mon,thu 10:00 · hourly
--every takes an interval: 30m · 2h · 1d
MODE is ask (default: edits and commands are refused, as nobody can approve them), plan,
auto-edit or yolo. Each run is saved as a conversation: vesper sessions."""


def command(argv: list[str]) -> int:
    import argparse

    from vesper.ui import console as out_console
    from vesper.ui import err_console

    if not argv or argv[0] in ("-h", "--help", "help"):
        out_console.print(USAGE, highlight=False)
        return 0
    action, rest = argv[0], argv[1:]
    try:
        if action == "add":
            ap = argparse.ArgumentParser(prog="vesper schedule add")
            ap.add_argument("name")
            ap.add_argument("prompt", nargs="+")
            group = ap.add_mutually_exclusive_group(required=True)
            group.add_argument("--at")
            group.add_argument("--every")
            ap.add_argument("-C", "--dir", default=".")
            ap.add_argument("--mode", default="ask", choices=MODES)
            ap.add_argument("--model")
            args = ap.parse_args(rest)
            when = args.at or f"every {args.every.removeprefix('every').strip()}"
            recipe = add(args.name, " ".join(args.prompt), Path(args.dir), when, args.mode, args.model)
            problem = None if job_installed() else install_job()
            out_console.print(f"Added {recipe['name']}: {recipe['when']} in {recipe['folder']} "
                              f"({recipe['mode']} mode). Next run {describe(recipe, time.time())['next']}.",
                              highlight=False)
            if problem:
                err_console.print(problem)
            return 0
        if action in ("list", "ls"):
            now = time.time()
            rows = [describe(r, now) for r in load()]
            if "--json" in rest:
                print(json.dumps(rows, ensure_ascii=False))
                return 0
            if not rows:
                out_console.print('No recipes yet. Add one: vesper schedule add NAME --at "daily 09:00" PROMPT',
                                  highlight=False)
                return 0
            for row in rows:
                tail = f" · vesper -r {row['session'][:8]}" if row["session"] else ""
                out_console.print(f"{row['name']}  {row['when']} · {row['mode']} · next {row['next']}\n"
                                  f"  {row['folder']}\n  last: {row['last']}{tail}", highlight=False)
            if not job_installed():
                err_console.print("The every-minute job is not installed, so nothing runs by itself. "
                                  "Adding a recipe installs it again.")
            return 0
        if action == "tick":
            tick()
            return 0
        if not rest:
            err_console.print(USAGE, highlight=False)
            return 2
        name = rest[0]
        if action == "run":
            result = run(name)
            if result.get("ok"):
                out_console.print(result.get("text") or "Done.", highlight=False)
            else:
                err_console.print(f"{name} failed: {result.get('error')}")
            if result.get("session"):
                out_console.print(f"Saved as a conversation: vesper -r {result['session'][:8]}", highlight=False)
            return 0 if result.get("ok") else 1
        if action in ("pause", "resume"):
            update(name, paused=action == "pause")
            out_console.print(f"{name} is {'paused' if action == 'pause' else 'back on'}.", highlight=False)
            return 0
        if action in ("rm", "remove", "delete"):
            remove(name)
            if not load():
                remove_job()
            out_console.print(f"Removed {name}.", highlight=False)
            return 0
    except ScheduleError as exc:
        err_console.print(str(exc))
        return 2
    err_console.print(USAGE, highlight=False)
    return 2
