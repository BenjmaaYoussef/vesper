"""Scheduled recipes (schedules.py). Offline: fake clock, fake spawn, and the fake model."""
import datetime as dt
import json
import os
import sys

import pytest

from vesper import schedules as sc


def at(day, hour=0, minute=0):
    """A local time in the week of Monday 2 Nov 2026 (day 0 = Monday)."""
    return dt.datetime(2026, 11, 2 + day, hour, minute).timestamp()


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    """No real login job, and a home folder of its own for each test."""
    monkeypatch.setenv("VESPER_HOME", str(tmp_path / "home"))
    calls = []
    monkeypatch.setattr(sc, "install_job", lambda: calls.append("install"))
    monkeypatch.setattr(sc, "remove_job", lambda: calls.append("remove"))
    monkeypatch.setattr(sc, "job_installed", lambda: "install" in calls and calls[-1] != "remove")
    return calls


@pytest.mark.parametrize("text, spec", [
    ("every 30m", {"every": 1800}), ("every 2 hours", {"every": 7200}), ("hourly", {"every": 3600}),
    ("09:00", {"days": list(range(7)), "hour": 9, "minute": 0}),
    ("daily 9:05", {"days": list(range(7)), "hour": 9, "minute": 5}),
    ("Weekdays 08:30", {"days": [0, 1, 2, 3, 4], "hour": 8, "minute": 30}),
    ("weekends 10:00", {"days": [5, 6], "hour": 10, "minute": 0}),
    ("thu,mon 23:59", {"days": [0, 3], "hour": 23, "minute": 59}),
])
def test_when_is_parsed(text, spec):
    assert sc.parse_when(text) == spec


@pytest.mark.parametrize("text", ["every 30s", "daily 25:00", "funday 09:00", "tomorrow", "mon 9:00 pm"])
def test_bad_when_is_refused(text):
    with pytest.raises(sc.ScheduleError):
        sc.parse_when(text)


def test_a_missed_slot_runs_once_and_intervals_count_from_the_last_run():
    recipe = {"when": "weekdays 09:00", "created": at(0, 8)}
    assert not sc.is_due(recipe, at(0, 8, 59))
    assert sc.is_due(recipe, at(0, 9))
    assert sc.is_due(recipe, at(2, 10))  # asleep since Monday: one run on waking, not three
    recipe["last_run"] = at(2, 10)
    assert not sc.is_due(recipe, at(2, 23)) and not sc.is_due(recipe, at(3, 8, 59))
    assert sc.is_due(recipe, at(3, 9))
    assert not sc.is_due({"when": "weekdays 09:00", "created": at(4, 10)}, at(6, 12))  # the weekend
    assert sc.next_time({"when": "weekdays 09:00"}, at(4, 10)) == at(7, 9)
    every = {"when": "every 2h", "created": at(0, 8)}
    assert not sc.is_due(every, at(0, 9, 59)) and sc.is_due(every, at(0, 10))
    assert sc.next_time(every, at(0, 9)) == at(0, 10)
    assert not sc.is_due({**every, "paused": True}, at(1))


def test_tick_starts_each_due_recipe_once(tmp_path, jobs):
    sc.add("a", "say hi", tmp_path, "every 1m", now=at(0, 8))
    sc.add("b", "say bye", tmp_path, "daily 12:00", now=at(0, 8))
    started = []

    def spawn(name):
        started.append(name)
        return 999999  # a pid that is not running

    assert sc.tick(at(0, 8, 1), spawn) == ["a"]
    assert sc.tick(at(0, 8, 1), spawn) == []  # the same minute again: nothing new
    assert sc.tick(at(0, 12, 5), spawn) == ["a", "b"]
    sc.update("a", pid=os.getpid())  # still running: skipped
    assert sc.tick(at(0, 13), spawn) == []
    with pytest.raises(sc.ScheduleError):
        sc.add("b", "again", tmp_path, "hourly")
    with pytest.raises(sc.ScheduleError):
        sc.add("c", "x", tmp_path / "missing", "hourly")


def test_a_run_is_saved_as_a_conversation(tmp_path, jobs, monkeypatch):
    monkeypatch.setenv("VESPER_FAKE_LLM", "1")
    sc.add("hello", "Say hello", tmp_path, "daily 09:00")
    result = sc.run("hello", limit=120)
    assert result["ok"], result
    from vesper.store import Store

    saved = Store(sc.home() / "vesper.db").get_session(result["session"])
    assert saved["source"] == "schedule" and saved["title"].startswith("hello · ")
    recipe = sc.load()[0]
    assert recipe["pid"] is None and recipe["last"]["session"] == result["session"] and recipe["last_run"]
    assert sc.describe(recipe, recipe["last"]["at"] + 60)["last"].startswith("ok")


def test_a_run_that_hangs_is_stopped(tmp_path, jobs, monkeypatch):
    sc.add("slow", "x", tmp_path, "hourly")
    monkeypatch.setattr(sc, "vesper_command", lambda: [sys.executable, "-c", "import time; time.sleep(60)"])
    result = sc.run("slow", limit=1)
    assert not result["ok"] and "Stopped" in result["error"]
    assert "failed" in sc.describe(sc.load()[0], result["at"] + 5)["last"]


def test_the_command(tmp_path, jobs, capsys):
    assert sc.command(["add", "nightly", "-C", str(tmp_path), "--every", "2h", "check", "the", "build"]) == 0
    assert jobs == ["install"]
    assert sc.command(["add", "bad", "-C", str(tmp_path), "--at", "noon", "x"]) == 2
    capsys.readouterr()
    sc.command(["list", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert [(r["name"], r["when"], r["mode"], r["prompt"]) for r in rows] == [
        ("nightly", "every 2h", "ask", "check the build")]
    assert sc.command(["pause", "nightly"]) == 0 and sc.load()[0]["paused"]
    assert sc.command(["rm", "nightly"]) == 0 and sc.load() == [] and jobs[-1] == "remove"
    assert sc.command(["rm", "nightly"]) == 2


def test_the_login_job_files():
    plist = sc.plist_text(["/usr/bin/python3", "-c", "x", "schedule", "tick"], sc.log_path())
    assert "<key>StartInterval</key><integer>60</integer>" in plist and "<key>PATH</key>" in plist
    assert "KeepAlive" not in plist
    service, timer = sc.unit_texts(["/usr/bin/python3", "-c", "import sys; x", "schedule", "tick"], sc.log_path())
    assert "Type=oneshot" in service and '"import sys; x"' in service and "OnCalendar=minutely" in timer


def test_the_slash_command_adds_in_the_current_folder(tmp_path, jobs, monkeypatch, capsys):
    from vesper import tui

    monkeypatch.setenv("VESPER_FAKE_LLM", "1")
    (tmp_path / "proj").mkdir()
    app = tui.App(tmp_path / "proj", "ask", {}, None)
    app.schedule('add notes --every 5m "list the TODO comments"')
    assert sc.load()[0]["folder"] == str((tmp_path / "proj").resolve())
    app.schedule("")
    assert "notes" in capsys.readouterr().out
    app.schedule("add --nonsense")  # argparse's error is printed, the prompt stays up
