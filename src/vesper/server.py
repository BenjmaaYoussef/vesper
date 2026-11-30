"""Vesper local API, behind the desktop window.

Binds to 127.0.0.1 only and requires a per-launch token on every /api call, so
other websites and other users on the machine cannot drive it. On top of that:
the Host header must name this server (DNS rebinding), cross-origin writes are
refused, every response carries strict security headers, and all input is
validated and size-capped.
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import traceback
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders

from vesper import __version__
from vesper import providers as prov

if getattr(sys, "frozen", False):
    BUNDLE = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    WEB_DIR = BUNDLE / "vesper" / "web"
else:
    WEB_DIR = Path(__file__).parent / "web"

CONFIG = prov.HOME / "config.json"
MAX_JSON_BYTES = 256 * 1024
MAX_QUESTION_CHARS = 100_000
MAX_CHAT_BYTES = 48 * 1024 * 1024  # a question with pasted images
MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_ATTACHMENTS = 20
STOP_GRACE_S = 1.5  # after Stop, how long the answer may take to finish cleanly before it is cut
STOP_WAIT_S = 30  # how long a new message waits for a stopped answer's model call to return
MAX_MODEL_LEN = 200
MAX_KEY_LEN = 500
AGENT_MODES = ("ask", "auto-edit", "yolo", "plan")
MAX_SESSIONS = 30
APPROVAL_TIMEOUT_S = 600
MAX_HISTORY_TURNS = 40
CHAT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SESSION_ID = re.compile(r"^[0-9a-f]{4,32}$")  # an id from the session database, or its first characters

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
}

DEFAULTS = {
    "provider": "ollama",
    "model": "",
    "workspace": "",
    "agent_mode": "ask",
    "thinking": "off",
    "small_provider": "",
    "small_model": "",
}


OBSOLETE_SETTINGS = ("embeddings", "embed_model", "chunk_size", "chunk_overlap", "k", "mode", "check")


def friendly_error(exc: Exception, provider: str) -> str:
    """A short message for an error from `provider`'s model."""
    from langgraph.errors import GraphRecursionError

    if isinstance(exc, GraphRecursionError):
        return ("The agent reached its step limit before finishing. Review what it has already done, "
                "then ask it to continue; if it repeated the same actions, narrow the task instead.")
    text = f"{type(exc).__name__}: {exc}"
    low = text.lower()
    p = prov.PROVIDERS.get(provider)
    label, local = (p.label, p.local) if p else (provider or "The provider", False)
    if "401" in text or "authentication" in low or "invalid x-api-key" in low or "incorrect api key" in low:
        if p is not None and p.key_env and not p.local and not prov._key(p):
            return f"Add your {label} API key first. Open Settings and paste a valid key."
        return f"{label} rejected the API key. Open Settings and paste a valid key."
    if "connection" in low and local:
        return f"Cannot reach {label}. Start it first (for Ollama: open the Ollama app or run `ollama serve`)."
    if "404" in text and "model" in low:
        return f"{label} does not know this model. Pick another one in the model menu."
    if "429" in text or "rate limit" in low or "quota" in low:
        return f"{label} says you hit a rate limit or ran out of credit."
    return text[:400]


# ----- input validation -----

def _bad(message: str):
    raise HTTPException(400, message)


def _text_field(name: str, value, max_len: int) -> str:
    if not isinstance(value, str):
        _bad(f"{name} must be text.")
    if len(value) > max_len:
        _bad(f"{name} must be at most {max_len} characters.")
    if "\n" in value or "\r" in value or "\x00" in value:
        _bad(f"{name} must be a single line.")
    return value.strip()


def _url_field(name: str, value) -> str:
    value = _text_field(name, value, MAX_KEY_LEN)
    if value:
        u = urlparse(value)
        if u.scheme not in ("http", "https") or not u.hostname:
            _bad(f"{name} must be empty or an http(s):// URL.")
        if u.username or u.password:
            _bad(f"{name} must not contain a user name or password. Put the key in the key field.")
        if u.hostname.startswith("169.254.") or u.hostname in ("metadata.google.internal",):
            _bad(f"{name} points at a cloud metadata address.")
    return value


def _check_field(name: str, value) -> object:
    """Validates one setting. Raises HTTPException(400) with a readable message."""
    if name == "provider":
        if value not in prov.PROVIDERS:
            _bad(f"Unknown provider {str(value)[:50]!r}.")
        return value
    if name in ("model", "small_model"):
        return _text_field(name, value, MAX_MODEL_LEN)
    if name == "small_provider":
        if value not in ("", *prov.PROVIDERS):
            _bad(f"Unknown provider {str(value)[:50]!r}.")
        return value
    if name == "agent_mode":
        if value not in AGENT_MODES:
            _bad("agent_mode must be ask, auto-edit, yolo or plan.")
        return value
    if name == "thinking":
        if value not in prov.THINKING:
            _bad("thinking must be off, low, medium or high.")
        return value
    if name == "workspace":
        value = _text_field(name, value, 4096)
        if not value:
            return ""
        folder = Path(os.path.expanduser(value))
        if not folder.is_absolute():
            _bad("The folder must be a full path.")
        try:
            folder = folder.resolve()
        except OSError:
            _bad("That folder cannot be opened.")
        if not folder.is_dir():
            _bad("That folder does not exist.")
        return str(folder)
    raise KeyError(name)


def validate_settings(values, current: dict) -> tuple[dict, dict, str | None]:
    """Checks a /api/settings body. Returns (new settings, {env var: key}, custom base URL or None).

    Unknown fields are ignored. Raises HTTPException(400) on the first bad value.
    """
    if not isinstance(values, dict):
        _bad("Settings must be a JSON object.")
    new = dict(current)
    for name, value in values.items():
        if name in DEFAULTS:
            new[name] = _check_field(name, value)

    env: dict[str, str] = {}
    keys = values.get("keys")
    if keys is not None:
        if not isinstance(keys, dict):
            _bad("keys must be an object of provider id to key.")
        for pid, key in keys.items():
            p = prov.PROVIDERS.get(pid)
            if not p or not p.key_env or key is None:
                continue  # unknown providers are ignored
            env[p.key_env] = _text_field(f"The {p.label} key", key, MAX_KEY_LEN)

    custom_url = values.get("custom_base_url")
    if custom_url is not None:
        custom_url = _url_field("custom_base_url", custom_url)
    return new, env, custom_url


def _load_saved_settings() -> dict:
    """config.json, keeping only values that still pass validation."""
    settings = dict(DEFAULTS)
    try:
        saved = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    except (OSError, ValueError):
        saved = {}
    if isinstance(saved, dict):
        for name, value in saved.items():
            if name in DEFAULTS:
                try:
                    settings[name] = _check_field(name, value)
                except HTTPException:
                    pass
    return settings


async def read_capped(request: Request, limit: int) -> bytes:
    """The request body, or HTTPException(413) once it grows past `limit` bytes."""
    size = f"{limit // (1024 * 1024)} MB" if limit >= 1024 * 1024 else f"{limit // 1024} KB"
    too_big = HTTPException(413, f"The request is larger than {size}.")
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit:
        raise too_big
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise too_big
    return bytes(data)


class GuardMiddleware:
    """Pure ASGI (so streaming is untouched).

    - Host must be one of `allowed_hosts` (blocks DNS rebinding). None skips this check.
    - Methods other than GET/HEAD with an Origin header must come from this server's origin.
    - Adds SECURITY_HEADERS to every response, including errors.
    """

    def __init__(self, app, allowed_hosts=None):
        self.app = app
        self.hosts = None if allowed_hosts is None else {h.lower() for h in allowed_hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_secure(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for k, v in SECURITY_HEADERS.items():
                    headers[k] = v
            await send(message)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host = headers.get("host", "").lower()
        if self.hosts is not None and host not in self.hosts:
            return await JSONResponse({"detail": "bad host"}, 403)(scope, receive, send_secure)
        origin = headers.get("origin")
        if scope["method"] not in ("GET", "HEAD") and origin is not None:
            allowed = {f"http://{h}" for h in (self.hosts if self.hosts is not None else {host})}
            if origin.lower() not in allowed:
                return await JSONResponse({"detail": "bad origin"}, 403)(scope, receive, send_secure)
        await self.app(scope, receive, send_secure)


class Engine:
    """Holds the settings, the model and the open chats."""

    def __init__(self):
        prov.HOME.mkdir(parents=True, exist_ok=True)
        try:
            prov.HOME.chmod(0o700)
        except OSError:  # Windows ignores POSIX modes
            pass
        self.settings = _load_saved_settings()
        try:
            self._config_mtime = CONFIG.stat().st_mtime_ns
        except OSError:
            self._config_mtime = None
        self._llm = None
        self._llm_key = None
        self._sessions: OrderedDict[str, dict] = OrderedDict()
        self._sessions_lock = threading.RLock()
        self._approvals: dict[str, dict] = {}
        self._history_db = None

    def history_db(self):
        """The SQLite session store shared with the terminal app; None if it cannot be opened."""
        if self._history_db is None:
            from vesper.store import Store

            try:
                self._history_db = Store()
            except Exception:  # noqa: BLE001 - the app works without saved history
                traceback.print_exc()
                self._history_db = False
        return self._history_db or None

    # ----- settings -----
    def sync_settings(self) -> None:
        """Re-read config.json when another Vesper process (the terminal app) changed it."""
        try:
            mtime = CONFIG.stat().st_mtime_ns
        except OSError:
            mtime = None
        if mtime != self._config_mtime:
            fresh = _load_saved_settings()
            if fresh != self.settings:
                self.settings, self._llm = fresh, None
            self._config_mtime = mtime

    def save(self, changed: dict | None = None):
        """Write `changed` (default: every setting) into config.json, keeping what else is there:
        the terminal app keeps its own values in the same file."""
        try:
            current = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
        except (OSError, ValueError):
            current = {}
        if not isinstance(current, dict):
            current = {}
        for name in OBSOLETE_SETTINGS:  # left by older versions
            current.pop(name, None)
        tmp = CONFIG.with_name(f"config.json.{secrets.token_hex(4)}.tmp")
        tmp.write_text(json.dumps({**current, **(self.settings if changed is None else changed)}, indent=2))
        os.replace(tmp, CONFIG)
        try:
            self._config_mtime = CONFIG.stat().st_mtime_ns
        except OSError:
            pass

    def update(self, values: dict) -> None:
        """Apply new settings; keys go to the .env file the terminal app reads too."""
        self.sync_settings()
        new, env, custom_url = validate_settings(values, self.settings)
        if custom_url is not None:
            env["CUSTOM_BASE_URL"] = custom_url
        if env:
            try:
                prov.save_user_settings(env)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        changed = {k: v for k, v in new.items() if self.settings.get(k) != v}
        self.settings = new
        if changed:
            self.save(changed)
        self._llm = None

    # ----- chat -----
    def llm(self):
        s = self.settings
        key = (s["provider"], s["model"], s["thinking"])
        if self._llm is None or self._llm_key != key:
            self._llm = prov.get_llm(s["provider"], s["model"] or None, thinking=s["thinking"])
            self._llm_key = key
        return self._llm

    def small_llm(self):
        """The model for summaries and titles (None: the main model does them)."""
        s = self.settings
        key = (s["small_provider"], s["small_model"])
        if getattr(self, "_small_key", None) != key:
            try:
                self._small = prov.get_small_llm(*key)
            except Exception:  # noqa: BLE001 - a broken small model falls back to the main one
                self._small = None
            self._small_key = key
        return self._small

    def stream_answer(self, question: str, chat_id: str | None = None, history: list | None = None,
                      session_id: str | None = None, attachments: list | None = None, images: list | None = None,
                      retry: bool = False, workspace: str | None = None):
        """Yields (event, data) pairs for the chat stream.

        `session_id` continues a conversation saved in the session database. `attachments` are
        paths of files or folders, `images` are pasted pictures ({name, mime, data} in base64).
        `retry` forgets the chat's last question and answer first, to ask again.
        """
        self.sync_settings()
        yield from self._stream_folder(question, chat_id or "default", history or [], session_id,
                                       attachments or [], images or [], retry, workspace)

    # ----- folder agent -----
    def _folder_session(self, chat_id: str, history: list, session_id: str | None = None,
                        workspace: str | None = None):
        """The agent session for one chat, with its own working folder and history."""
        from langchain_core.messages import AIMessage, HumanMessage

        from vesper import permissions
        from vesper.coder import Session
        from vesper.workspace import Workspace

        s = self.settings
        key = (s["provider"], s["model"], s["thinking"])
        rules, hosts = permissions.load_rules("allow_commands"), permissions.load_rules("allow_hosts")
        with self._sessions_lock:
            entry = self._sessions.get(chat_id)
            if entry is None and session_id:
                db = self.history_db()
                saved_ref = db.get_session(session_id) if db is not None else None
                if saved_ref:
                    entry = next((item for item in self._sessions.values()
                                  if item["session"].id == saved_ref["id"]), None)
                    if entry is not None:
                        self._sessions[chat_id] = entry  # aliases of the same saved conversation share its lock
            if entry is not None and (entry["lock"].locked() or entry["key"] == key):
                self._sessions.move_to_end(chat_id)
                if not entry["lock"].locked():
                    ws = entry["session"].workspace
                    ws.mode = s["agent_mode"]
                    ws.rules, ws.hosts = rules, hosts
                return entry
            db = self.history_db()
            saved = db.get_session(session_id) if db is not None and session_id and entry is None else None
            # A running or resumed chat must never follow another chat's folder selection.
            cwd = (str(entry["session"].workspace.root) if entry is not None else
                   saved["cwd"] if saved and Path(saved["cwd"]).is_dir() else workspace or s["workspace"])
            ws = Workspace(Path(cwd), mode=s["agent_mode"], rules=rules, hosts=hosts,
                           on_rule=lambda key, rule: permissions.save_rule(rule, key))
            session = Session(self.llm(), ws, db, session_id=saved["id"] if saved else None, source="desktop",
                              provider=s["provider"], model=s["model"],
                              context_tokens=prov.context_tokens(s["provider"], s["model"]))
            if entry is not None:
                old = entry["session"]  # same chat, new model: keep the conversation and its saved row
                session.history, session.id, session.title, session._saved = old.history, old.id, old.title, old._saved
                session._copies, ws.tasks = old._copies, old.workspace.tasks
            elif saved:
                pass  # the history came from the database
            else:
                for turn in history[-MAX_HISTORY_TURNS:]:
                    text = str(turn.get("text", ""))[:20000] if isinstance(turn, dict) else ""
                    if text:
                        session.history.append(HumanMessage(text) if turn.get("role") == "user" else AIMessage(text))
            previous = entry
            entry = {"key": key, "session": session, "lock": threading.Lock()}
            if previous is not None:
                for alias, item in list(self._sessions.items()):
                    if item is previous:
                        self._sessions[alias] = entry
            self._sessions[chat_id] = entry
            while len(self._sessions) > MAX_SESSIONS:
                oldest_idle = next((cid for cid, item in self._sessions.items()
                                    if cid != chat_id and not item["lock"].locked()), None)
                if oldest_idle is None:
                    break  # never lose a running chat's stop and approval controls
                del self._sessions[oldest_idle]
            return entry

    def _stream_folder(self, question: str, chat_id: str, history: list, session_id: str | None = None,
                       attachments: list | None = None, images: list | None = None, retry: bool = False,
                       workspace: str | None = None):
        s = self.settings
        if not s["workspace"]:  # no project opened yet: start in the home folder, like a terminal does
            s["workspace"] = str(Path.home())
        try:
            with self._sessions_lock:
                entry = self._folder_session(chat_id, history, session_id, workspace)
                acquired = entry["lock"].acquire(blocking=False)
        except Exception as exc:
            yield "error", {"message": friendly_error(exc, s["provider"])}
            yield "done", {}
            return
        if not acquired and entry.get("stopping"):
            # A stopped answer lets go as soon as the model call it was waiting on returns.
            acquired = entry["lock"].acquire(timeout=STOP_WAIT_S)
        if not acquired:
            yield "error", {"message": "This chat is still answering. Wait for it or stop it first."}
            yield "done", {}
            return

        events: queue.Queue = queue.Queue()
        closed = threading.Event()
        mine: list[str] = []
        session = entry["session"]
        def stop():
            if entry["lock"].locked():  # only a turn still running is "stopping"
                entry["stopping"] = True
            closed.set()
            session.workspace.cancel()
            events.put(("stopped", {}))
            # Give the turn a moment to save and finish; then end the answer in the app anyway,
            # even if a model call is still waiting on the provider.
            timer = threading.Timer(STOP_GRACE_S, events.put, args=(None,))
            timer.daemon = True
            timer.start()
            for aid in list(mine):
                slot = self._approvals.get(aid)
                if slot is not None:
                    slot["answer"] = "no"
                    slot["event"].set()

        entry["stop"] = stop
        if retry:
            session.drop_last_turn()
        try:
            from vesper.commands import expand

            command = expand(session.workspace.root, question) if question.startswith("/") else None
            text, image_blocks, shown = self._attach(session.workspace, command or question, attachments or [], images or [])
            shown["question"] = question  # the chat shows "/name args"; the model gets the command's text
        except HTTPException as exc:
            entry["lock"].release()
            yield "error", {"message": exc.detail}
            yield "done", {}
            return

        def approve(action: dict) -> str:
            if closed.is_set():
                return "no"
            aid = secrets.token_hex(8)
            slot = {"event": threading.Event(), "answer": "no"}
            self._approvals[aid] = slot
            mine.append(aid)
            events.put(("approval", {"id": aid, **action}))
            if closed.is_set():  # stop may have raced with creating the approval slot
                slot["event"].set()
            answered = slot["event"].wait(APPROVAL_TIMEOUT_S)
            self._approvals.pop(aid, None)
            if not answered:
                events.put(("approval_done", {"id": aid, "answer": "no", "timeout": True}))
            return slot["answer"] if answered and not closed.is_set() else "no"

        session.workspace.approve = approve
        # Shown live by the app: output of a running command, and edits that needed no approval.
        session.workspace.on_output = lambda line: events.put(("output", {"line": line[:2000]}))
        session.workspace.on_auto = lambda action: events.put(("auto", action))
        session.emit = lambda kind, data: events.put((kind, data))  # checks show while they run
        session.small_llm = self.small_llm()
        self._set_switcher(session)
        def work():
            try:
                for item in session.ask(text, shown=shown["question"], images=image_blocks):
                    if closed.is_set():
                        break
                    if item[0] != "done":
                        events.put(item)
            except Exception as exc:
                traceback.print_exc()
                events.put(("error", {"message": friendly_error(exc, s["provider"])}))
            finally:
                # Capture this turn's revision before another window can start a turn.
                try:
                    db = self.history_db()
                    row = db.get_session(session.id) if db is not None else None
                    if row is not None:
                        events.put(("saved", {"id": session.id, "updated_at": row["updated_at"]}))
                finally:
                    entry["stopping"] = False
                    entry["lock"].release()
                    events.put(None)

        threading.Thread(target=work, daemon=True).start()
        try:
            yield "session", {"id": session.id, "cwd": str(session.workspace.root)}
            if shown["names"] or shown["problems"]:
                yield "attached", {"names": shown["names"], "problems": shown["problems"]}
            while True:
                item = events.get()
                if item is None:
                    break
                yield item
        finally:
            # The client went away or the answer ended: stop commands, refuse anything still waiting.
            closed.set()
            session.workspace.cancel()
            if entry.get("stop") is stop:
                entry.pop("stop", None)
            for aid in mine:
                slot = self._approvals.pop(aid, None)
                if slot is not None:
                    slot["answer"] = "no"
                    slot["event"].set()
        yield "done", {}

    @staticmethod
    def _attach(workspace, question: str, refs: list, images: list):
        """(message text, image blocks, {"question", "names", "problems"}) for one question."""
        import base64
        import binascii

        from vesper import attachments as att

        out = att.attach(workspace, [r for r in refs if isinstance(r, str)][:MAX_ATTACHMENTS])
        att.mentions(workspace, question, out)  # @https://... pages and @Name definitions
        for img in images[:att.MAX_IMAGES]:
            name = str(img.get("name") or "pasted image")[:120] if isinstance(img, dict) else "image"
            mime = img.get("mime") if isinstance(img, dict) else None
            if mime not in att.IMAGE_TYPES.values():
                out.problems.append(f"{name}: only PNG, JPEG, GIF and WebP images can be attached")
                continue
            try:
                data = base64.b64decode(str(img.get("data", "")), validate=True)
            except (binascii.Error, ValueError):
                out.problems.append(f"{name}: the image data is damaged")
                continue
            if len(data) > att.MAX_IMAGE_BYTES:
                out.problems.append(f"{name}: images must be under 5 MB")
                continue
            out.images.append(att.image_block(data, mime, name))
            out.names.append(name)
        return out.message(question), out.images, {"question": question, "names": out.names, "problems": out.problems}

    def steer_chat(self, chat_id: str, text: str) -> bool:
        """Add a message to a running answer; False when nothing is running."""
        entry = self._sessions.get(chat_id)
        return bool(entry and entry["lock"].locked() and not entry.get("stopping") and entry["session"].steer(text))

    def stop_chat(self, chat_id: str) -> bool:
        """Stop a running answer: end its command and refuse the next tool call."""
        entry = self._sessions.get(chat_id)
        stop = entry.get("stop") if entry else None
        if stop is None:
            return False
        stop()
        return True

    def shutdown(self, timeout: float = 2.0) -> None:
        """The app is quitting: stop every running answer and give each a moment to save."""
        with self._sessions_lock:
            entries = list({id(e): e for e in self._sessions.values()}.values())
        for entry in entries:
            stop = entry.get("stop")
            if stop is not None and entry["lock"].locked():
                entry["session"]._log("interrupt", "quit")  # shown as "cut off" with a Continue button next time
            if stop is not None:
                stop()
        deadline = time.monotonic() + timeout
        for entry in entries:
            if entry["lock"].acquire(timeout=max(0.0, deadline - time.monotonic())):
                entry["lock"].release()
        from vesper import mcp

        mcp.manager().close()  # the engine exits with os._exit, which skips atexit: stop the servers here
        from vesper.workspace import stop_all_jobs

        stop_all_jobs()  # and the background commands
        from vesper import diagnostics

        diagnostics.manager().close()  # and the language servers
        from vesper import browser

        browser.shutdown()  # and the headless browser

    def rewind_chat(self, chat_id: str, session_id: str | None, from_end: int, expect: str | None, files: bool,
                    turn: str | None = None) -> dict:
        """Forget one of the user's messages and everything after it (to edit and send it again)."""
        entry, session = self._idle_session(chat_id, session_id)
        try:
            return session.rewind(from_end, expect, files, turn=turn)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        finally:
            entry["lock"].release()

    def rename_chat(self, session_id: str, title: str) -> None:
        db = self.history_db()
        if db is None:
            raise HTTPException(503, "The session database cannot be opened.")
        if db.get_session(session_id) is None:
            raise HTTPException(404, "That conversation is not in the history.")
        with self._sessions_lock:
            for entry in self._sessions.values():
                if entry["session"].id == session_id:
                    entry["session"].title = title
        db.update_session(session_id, title=title)

    def answer_approval(self, aid: str, answer: str) -> bool:
        slot = self._approvals.get(aid)
        if slot is None:
            return False
        slot["answer"] = answer
        slot["event"].set()
        return True

    def _idle_session(self, chat_id: str, session_id: str | None):
        """(entry, session) of a chat that is not answering right now, with its lock held."""
        if not self.settings["workspace"]:
            raise HTTPException(409, "Open a folder first.")
        try:
            with self._sessions_lock:
                entry = self._folder_session(chat_id, [], session_id)
                acquired = entry["lock"].acquire(blocking=False)
        except Exception as exc:
            raise HTTPException(409, friendly_error(exc, self.settings["provider"])) from exc
        if not acquired and entry.get("stopping"):  # just stopped: its model call is still returning
            acquired = entry["lock"].acquire(timeout=STOP_WAIT_S)
        if not acquired:
            raise HTTPException(409, "This chat is still answering. Wait for it or stop it first.")
        return entry, entry["session"]

    def undo_chat(self, chat_id: str, session_id: str | None = None) -> tuple[list[str], str]:
        """Put back the files the agent's latest edits changed. Returns their paths and what happened to an auto-commit."""
        entry, session = self._idle_session(chat_id, session_id)
        try:
            paths = session.undo()
            return paths, session.undo_note if paths else ""
        except OSError as exc:
            raise HTTPException(500, f"Could not put the files back: {exc}") from exc
        finally:
            entry["lock"].release()

    # ----- git safety net -----
    def git_state(self, folder: str) -> dict:
        """What the Git section of the Environment panel shows for a chat's folder."""
        from vesper import gitnet

        root = Path(folder).expanduser()
        repo = gitnet.repo_root(root) if root.is_dir() else None
        if repo is None:
            return {"repo": None}
        wt = gitnet.worktree_of(root)
        return {"repo": str(repo), "branch": gitnet.git(repo, "branch", "--show-current")[1].strip(),
                "auto": gitnet.enabled(root), "blocked": gitnet.blocked(repo),
                "worktree": None if wt is None else {"branch": wt["branch"], "base": wt["base"], "main": str(wt["main"]),
                                                     "lost": list(gitnet.discard_counts(wt))}}

    def git_action(self, chat_id: str, session_id: str | None, action: str, name: str = "") -> dict:
        """auto_on / auto_off for the chat's folder; worktree / merge / discard move the chat."""
        from vesper import gitnet

        entry, session = self._idle_session(chat_id, session_id)
        try:
            ws = session.workspace
            if action in ("auto_on", "auto_off"):
                gitnet.set_enabled(ws.root, action == "auto_on")
                return {"message": "Auto-commit is on for this folder." if action == "auto_on" else "Auto-commit is off."}
            info = gitnet.worktree_of(ws.root)
            if action == "worktree":
                if info is not None:
                    raise HTTPException(409, "This chat already works in a separate copy.")
                path, branch, notes = gitnet.start_worktree(ws.root, name or session.title)
                if path is None:
                    raise HTTPException(409, notes[0] if notes else "Could not make a copy.")
                ws.change_directory(str(path))
                return {"message": f"This chat now works in its own copy, on branch {branch}.", "notes": notes,
                        "cwd": str(ws.root)}
            if info is None:
                raise HTTPException(409, "This chat is not in a separate copy.")
            if action == "merge":
                busy = [e for e in self._sessions.values() if e is not entry and e["lock"].locked()
                        and Path(e["session"].workspace.root).resolve().is_relative_to(info["main"])]
                if busy:
                    raise HTTPException(409, "Another chat is working in the main checkout. Wait for it, then merge.")
                merged, said = gitnet.merge_worktree(info, gitnet.subject(session.title or "Work from " + info["branch"]))
                if not merged:
                    raise HTTPException(409, said)
                ws.change_directory(str(info["main"]))
                return {"message": said, "cwd": str(ws.root)}
            if action == "discard":
                ws.change_directory(str(info["main"]))
                gitnet.remove_worktree(info, force=True)
                return {"message": f"The copy and branch {info['branch']} were deleted.", "cwd": str(ws.root)}
            raise HTTPException(400, "Unknown git action.")
        finally:
            entry["lock"].release()

    def chat_changes(self, chat_id: str, session_id: str | None = None) -> list[dict]:
        """Files a chat changed, with diffs. Read-only, so it also works while the chat answers."""
        with self._sessions_lock:
            entry = self._folder_session(chat_id, [], session_id)
        return entry["session"].changes()

    def revert_chat_file(self, chat_id: str, path: str, session_id: str | None = None) -> bool:
        entry, session = self._idle_session(chat_id, session_id)
        try:
            return session.revert_file(path)
        except OSError as exc:
            raise HTTPException(500, f"Could not put the file back: {exc}") from exc
        finally:
            entry["lock"].release()

    def chat_checkpoints(self, chat_id: str, session_id: str | None = None) -> list[dict]:
        """The turns that changed files (the checkpoint timeline). Read-only."""
        with self._sessions_lock:
            entry = self._folder_session(chat_id, [], session_id)
        return entry["session"].checkpoints()

    def restore_chat_checkpoint(self, chat_id: str, turn: str, session_id: str | None = None) -> list[str]:
        entry, session = self._idle_session(chat_id, session_id)
        try:
            return session.restore_checkpoint(turn)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(500, f"Could not put the files back: {exc}") from exc
        finally:
            entry["lock"].release()

    def compact_chat(self, chat_id: str, session_id: str | None = None) -> dict:
        """Summarize the older turns of a chat to free context."""
        entry, session = self._idle_session(chat_id, session_id)
        try:
            before = session.tokens["context"]
            session.small_llm = self.small_llm()
            done = session.compact()
            from vesper.coder import context_report

            report = context_report(session.history, session.workspace, session.provider, session.model, session.context_tokens)
            return {"compacted": done, "before": before, "context": report["used"], "context_report": report}
        finally:
            entry["lock"].release()

    def forget_chat(self, chat_id: str) -> None:
        with self._sessions_lock:
            entry = self._sessions.get(chat_id)
            if entry and entry["lock"].locked():
                raise HTTPException(409, "Stop this conversation and wait for it to finish first.")
            self._sessions.pop(chat_id, None)

    # ----- saved sessions (the SQLite database the terminal app writes too) -----
    def saved_sessions(self, limit: int = 100, query: str | None = None) -> list[dict]:
        db = self.history_db()
        rows = db.list_sessions(limit, query=query) if db is not None else []
        with self._sessions_lock:
            working = {entry["session"].id for entry in self._sessions.values() if entry["lock"].locked()}
        return [{**row, "working": row["id"] in working} for row in rows]

    def saved_session(self, session_id: str) -> dict | None:
        """One saved conversation with its turns, ready for the app to draw."""
        from vesper.coder import context_report, transcript
        from vesper.workspace import Workspace

        db = self.history_db()
        row = db.get_session(session_id) if db is not None else None
        if row is None:
            return None
        messages = db.load_messages(row["id"])
        s = self.settings
        workspace = Workspace(Path(row["cwd"]), mode=s["agent_mode"])
        report = context_report(messages, workspace, s["provider"], s["model"])
        with self._sessions_lock:
            running = any(e["session"].id == row["id"] and e["lock"].locked() for e in self._sessions.values())
        return {**row, "turns": transcript(messages), "context_report": report, "last_usage": db.last_usage(row["id"]),
                "cut_off": not running and bool(messages) and db.cut_off(row["id"])}

    def _set_switcher(self, session) -> None:
        """Automatic switching on: give the chat a fallback order (kept across its turns)."""
        from vesper import fallback

        fb = fallback.settings()
        if not fb["enabled"]:
            session.switcher = None
            return
        s = self.settings
        key = (s["provider"], s["model"], json.dumps(fb["chain"]))
        if session.switcher is None or getattr(session, "_switcher_key", None) != key:
            session.switcher = fallback.Switcher(lambda: fallback.chain_for(s["provider"], s["model"] or prov.PROVIDERS[s["provider"]].chat_model))
            session._switcher_key = key

    def busy_count(self) -> int:
        """How many answers are running right now (the desktop app asks before quitting)."""
        with self._sessions_lock:
            return len({id(e) for e in self._sessions.values() if e["lock"].locked()})

    def delete_saved_session(self, session_id: str) -> None:
        db = self.history_db()
        if db is None:
            raise HTTPException(503, "The session database cannot be opened.")
        row = db.get_session(session_id)
        if row is None:
            raise HTTPException(404, "That conversation is not in the history.")
        session_id = row["id"]
        with self._sessions_lock:
            matching = [(chat_id, entry) for chat_id, entry in self._sessions.items()
                        if entry["session"].id == session_id]
            if any(entry["lock"].locked() for _, entry in matching):
                raise HTTPException(409, "Stop this conversation and wait for it to finish first.")
            for chat_id, _ in matching:
                del self._sessions[chat_id]
            db.delete_session(session_id)

    # ----- view -----
    def state(self) -> dict:
        """Everything the UI shows. Never includes an API key, only whether one is set."""
        return {
            "providers": [
                {
                    "id": p.id, "label": p.label, "local": p.local, "key_url": p.key_url,
                    "needs_key": bool(p.key_env) and not p.local,
                    "has_key": bool(prov._key(p)), "chat_model": p.chat_model,
                    "suggestions": list(p.suggestions),
                }
                for p in prov.PROVIDERS.values()
            ],
            "custom_base_url": os.getenv("CUSTOM_BASE_URL", ""),
            "settings": dict(self.settings),
            "version": __version__,
            "home": str(Path.home()),
        }


def create_app(token: str, engine: Engine | None = None, allowed_hosts=None) -> FastAPI:
    """`allowed_hosts`: accepted Host headers, e.g. ["127.0.0.1:8123", "localhost:8123"].
    None skips the Host check (tests); the desktop app always passes the real ones."""
    engine = engine or Engine()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.add_middleware(GuardMiddleware, allowed_hosts=allowed_hosts)
    expected = token.encode()

    def auth(x_token: str = Header(default="")):
        if not hmac.compare_digest(x_token.encode(), expected):
            raise HTTPException(401, "bad token")

    async def json_body(request: Request):
        try:
            return json.loads(await read_capped(request, MAX_JSON_BYTES))
        except ValueError:
            raise HTTPException(400, "The request body must be JSON.") from None

    @app.get("/")
    def index():
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/state", dependencies=[Depends(auth)])
    def state():
        engine.sync_settings()
        return engine.state()

    @app.post("/api/settings", dependencies=[Depends(auth)])
    async def settings(request: Request):
        engine.update(await json_body(request))
        return engine.state()

    @app.get("/api/models", dependencies=[Depends(auth)])
    def models(provider: str):  # sync: FastAPI runs it in a worker thread
        if provider not in prov.PROVIDERS:
            raise HTTPException(404, "unknown provider")
        return prov.model_catalog(provider)

    @app.get("/api/dictation/progress", dependencies=[Depends(auth)])
    async def dictation_progress():
        from vesper.dictation import progress

        return await run_in_threadpool(progress)

    @app.post("/api/dictation", dependencies=[Depends(auth)])
    async def dictation(request: Request):
        audio = await read_capped(request, MAX_AUDIO_BYTES)
        if not audio:
            raise HTTPException(400, "The recording is empty.")
        from vesper.dictation import transcribe

        try:
            text = await run_in_threadpool(transcribe, audio)
        except ImportError:
            raise HTTPException(503, 'Dictation is not installed. Install Vesper with the "dictation" extra.') from None
        except Exception:
            raise HTTPException(503, "Dictation failed. Check your recording and internet connection for the first model download.") from None
        return {"text": text}

    @app.post("/api/chat", dependencies=[Depends(auth)])
    async def chat(request: Request):
        try:
            body = json.loads(await read_capped(request, MAX_CHAT_BYTES))
        except ValueError:
            raise HTTPException(400, "The request body must be JSON.") from None
        question = body.get("question") if isinstance(body, dict) else None
        if question is not None and not isinstance(question, str):
            raise HTTPException(400, "question must be text.")
        question = (question or "").strip()
        if not question:
            raise HTTPException(400, "empty question")
        if len(question) > MAX_QUESTION_CHARS:
            raise HTTPException(400, f"The question is longer than {MAX_QUESTION_CHARS} characters.")
        chat_id = body.get("chat_id") or "default"
        if not isinstance(chat_id, str) or not CHAT_ID.match(chat_id):
            raise HTTPException(400, "chat_id must be 1-64 letters, digits, - or _.")
        history = body.get("history") or []
        if not isinstance(history, list):
            raise HTTPException(400, "history must be a list.")
        session_id = body.get("session_id")
        if session_id is not None and not (isinstance(session_id, str) and SESSION_ID.match(session_id)):
            raise HTTPException(400, "session_id is not a session id.")

        attachments, images = body.get("attachments") or [], body.get("images") or []
        if not isinstance(attachments, list) or not isinstance(images, list):
            raise HTTPException(400, "attachments and images must be lists.")
        retry = body.get("retry") is True
        workspace = _check_field("workspace", body["workspace"]) if "workspace" in body else None

        def events():
            for event, data in engine.stream_answer(question, chat_id, history, session_id, attachments, images, retry, workspace):
                yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.post("/api/approve", dependencies=[Depends(auth)])
    async def approve(request: Request):
        body = await json_body(request)
        aid = body.get("id") if isinstance(body, dict) else None
        answer = body.get("answer") if isinstance(body, dict) else None
        if not isinstance(aid, str) or answer not in ("yes", "always", "no"):
            raise HTTPException(400, "Send an id and an answer: yes, always or no.")
        if not engine.answer_approval(aid, answer):
            raise HTTPException(404, "That request is no longer waiting.")
        return {"ok": True}

    async def chat_ref(request: Request, chat_id: str) -> str | None:
        """Checks a chat id from the path; returns the saved-session id from the body, if any."""
        if not CHAT_ID.match(chat_id):
            raise HTTPException(400, "chat_id must be 1-64 letters, digits, - or _.")
        body = await json_body(request)
        session_id = body.get("session_id") if isinstance(body, dict) else None
        if session_id is not None and not (isinstance(session_id, str) and SESSION_ID.match(session_id)):
            raise HTTPException(400, "session_id is not a session id.")
        return session_id

    @app.post("/api/chats/{chat_id}/undo", dependencies=[Depends(auth)])
    async def undo(request: Request, chat_id: str):
        session_id = await chat_ref(request, chat_id)
        paths, note = await run_in_threadpool(engine.undo_chat, chat_id, session_id)
        return {"paths": paths, "note": note}

    @app.get("/api/git", dependencies=[Depends(auth)])
    def get_git(folder: str = ""):
        return engine.git_state(str(check_folder(folder)))

    @app.post("/api/chats/{chat_id}/git", dependencies=[Depends(auth)])
    async def chat_git(request: Request, chat_id: str):
        if not CHAT_ID.match(chat_id):
            raise HTTPException(400, "chat_id must be 1-64 letters, digits, - or _.")
        body = await json_body(request)  # read once: the body is a stream
        session_id = body.get("session_id") if isinstance(body, dict) else None
        if session_id is not None and not (isinstance(session_id, str) and SESSION_ID.match(session_id)):
            raise HTTPException(400, "session_id is not a session id.")
        action = body.get("action") if isinstance(body, dict) else None
        if action not in ("auto_on", "auto_off", "worktree", "merge", "discard"):
            raise HTTPException(400, 'Send {"action": "auto_on" | "auto_off" | "worktree" | "merge" | "discard"}.')
        name = body.get("name") if isinstance(body.get("name"), str) else ""  # body is a dict: action was checked
        return await run_in_threadpool(engine.git_action, chat_id, session_id, action, name[:60])

    @app.get("/api/chats/{chat_id}/changes", dependencies=[Depends(auth)])
    def chat_changes(chat_id: str, session_id: str = ""):
        if not CHAT_ID.match(chat_id) or (session_id and not SESSION_ID.match(session_id)):
            raise HTTPException(400, "Bad chat or session id.")
        if not engine.settings["workspace"]:
            return {"files": []}
        return {"files": engine.chat_changes(chat_id, session_id or None)}

    @app.post("/api/chats/{chat_id}/changes/revert", dependencies=[Depends(auth)])
    async def revert_file(request: Request, chat_id: str):
        body = await json_body(request)
        session_id = body.get("session_id") if isinstance(body, dict) else None
        path = body.get("path") if isinstance(body, dict) else None
        if not CHAT_ID.match(chat_id) or (session_id is not None and not (isinstance(session_id, str) and SESSION_ID.match(session_id))):
            raise HTTPException(400, "Bad chat or session id.")
        if not isinstance(path, str) or not path:
            raise HTTPException(400, "Send the path of the file to put back.")
        if not await run_in_threadpool(engine.revert_chat_file, chat_id, path, session_id):
            raise HTTPException(404, "Vesper has no copy of that file from this conversation.")
        return {"ok": True}

    @app.get("/api/chats/{chat_id}/checkpoints", dependencies=[Depends(auth)])
    def chat_checkpoints(chat_id: str, session_id: str = ""):
        if not CHAT_ID.match(chat_id) or (session_id and not SESSION_ID.match(session_id)):
            raise HTTPException(400, "Bad chat or session id.")
        if not engine.settings["workspace"]:
            return {"checkpoints": []}
        return {"checkpoints": engine.chat_checkpoints(chat_id, session_id or None)}

    @app.post("/api/chats/{chat_id}/checkpoints/restore", dependencies=[Depends(auth)])
    async def restore_checkpoint(request: Request, chat_id: str):
        body = await json_body(request)
        session_id = body.get("session_id") if isinstance(body, dict) else None
        turn = body.get("turn") if isinstance(body, dict) else None
        if not CHAT_ID.match(chat_id) or (session_id is not None and not (isinstance(session_id, str) and SESSION_ID.match(session_id))):
            raise HTTPException(400, "Bad chat or session id.")
        if not isinstance(turn, str) or not turn:
            raise HTTPException(400, "Send the turn to go back to.")
        paths = await run_in_threadpool(engine.restore_chat_checkpoint, chat_id, turn, session_id)
        return {"restored": paths}

    @app.post("/api/chats/{chat_id}/compact", dependencies=[Depends(auth)])
    async def compact(request: Request, chat_id: str):
        session_id = await chat_ref(request, chat_id)
        return await run_in_threadpool(engine.compact_chat, chat_id, session_id)

    @app.get("/api/permissions", dependencies=[Depends(auth)])
    def get_permissions():
        from vesper import permissions

        return {"commands": permissions.load_rules("allow_commands"), "hosts": permissions.load_rules("allow_hosts"),
                "safe": list(permissions.SAFE_COMMANDS)}

    def mcp_state():
        from vesper import mcp

        root = engine.settings["workspace"] or str(Path.home())
        path = mcp.user_config_path()
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        except OSError:
            text = ""
        return {"servers": mcp.status(root), "problems": mcp.problems(root), "config_path": str(path),
                "config": text, "folder": root}

    @app.get("/api/commands", dependencies=[Depends(auth)])
    def get_commands():
        from vesper.commands import find_commands, find_skills

        root = engine.settings["workspace"] or str(Path.home())
        return {"commands": [{k: c[k] for k in ("name", "description", "hint", "scope")} for c in find_commands(root).values()],
                "skills": [{k: s[k] for k in ("name", "description", "scope")} for s in find_skills(root)]}

    def check_folder(folder) -> Path:
        path = Path(folder if isinstance(folder, str) and folder else engine.settings["workspace"] or Path.home()).expanduser()
        if not path.is_dir():
            raise HTTPException(400, "That folder does not exist.")
        return path

    @app.get("/api/check", dependencies=[Depends(auth)])
    def get_check(folder: str = ""):
        from vesper import checks

        path = check_folder(folder)
        return {"folder": str(path), "command": checks.command_for(path), "suggestion": checks.suggest(path)}

    @app.post("/api/check", dependencies=[Depends(auth)])
    async def set_check(request: Request):
        from vesper import checks

        body = await json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get("command", ""), str):
            raise HTTPException(400, 'Send {"folder": "...", "command": "..."}; an empty command turns checks off.')
        path = check_folder(body.get("folder"))
        try:
            command = checks.set_command(path, body.get("command", ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"folder": str(path), "command": command, "suggestion": checks.suggest(path)}

    @app.get("/api/mcp", dependencies=[Depends(auth)])
    def get_mcp():
        return mcp_state()

    @app.post("/api/mcp/{action}", dependencies=[Depends(auth)])
    async def change_mcp(action: str, request: Request):
        from vesper import mcp

        body = await json_body(request)
        body = body if isinstance(body, dict) else {}
        name = body.get("name")
        if name is not None and (not isinstance(name, str) or not mcp.NAME.match(name)):
            raise HTTPException(400, "Bad server name.")
        root = engine.settings["workspace"] or str(Path.home())
        if action == "approve":
            await run_in_threadpool(mcp.approve, root, name)
            await run_in_threadpool(mcp.manager().for_root, root)
        elif action == "restart":
            await run_in_threadpool(mcp.manager().restart, root, name)
        elif action == "config":
            text = body.get("text")
            if not isinstance(text, str) or len(text) > 200_000:
                raise HTTPException(400, "Send the file's text.")
            try:
                data = json.loads(text) if text.strip() else {"mcpServers": {}}
            except ValueError as exc:
                raise HTTPException(400, f"Not valid JSON: {exc}") from None
            if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
                raise HTTPException(400, 'The file must be an object with "mcpServers": {name: {...}}.')
            path = mcp.user_config_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            await run_in_threadpool(mcp.manager().restart, root, None)
        else:
            raise HTTPException(404, "Unknown action.")
        return mcp_state()

    @app.post("/api/permissions/remove", dependencies=[Depends(auth)])
    async def remove_permission(request: Request):
        from vesper import permissions

        body = await json_body(request)
        kind = body.get("kind") if isinstance(body, dict) else None
        rule = body.get("rule") if isinstance(body, dict) else None
        if kind not in ("commands", "hosts") or not isinstance(rule, str) or len(rule) > 500:
            raise HTTPException(400, "Send kind (commands or hosts) and the rule to remove.")
        permissions.remove_rule(rule, "allow_commands" if kind == "commands" else "allow_hosts")
        return get_permissions()

    @app.get("/api/fallback", dependencies=[Depends(auth)])
    def fallback_state(order: int = 0):
        from vesper import fallback

        fb = fallback.settings()
        s = engine.settings
        out = {**fb, "order": None}
        if order:  # reads every provider's model list: a few seconds the first time
            out["order"] = fallback.chain_for(s["provider"], s["model"] or prov.PROVIDERS[s["provider"]].chat_model)
        return out

    @app.post("/api/fallback", dependencies=[Depends(auth)])
    async def fallback_save(request: Request):
        from vesper import fallback

        body = await json_body(request)
        if not isinstance(body, dict):
            raise HTTPException(400, "Send a JSON object.")
        try:
            saved = fallback.save(enabled=body["enabled"] if isinstance(body.get("enabled"), bool) else None,
                                  chain=body["chain"] if "chain" in body else False)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {**saved, "order": None}

    @app.get("/api/busy", dependencies=[Depends(auth)])
    def busy():
        return {"working": engine.busy_count()}

    @app.get("/api/sessions", dependencies=[Depends(auth)])
    def sessions(limit: int = 100, q: str = ""):
        if len(q) > 200:
            raise HTTPException(400, "Search must be at most 200 characters.")
        return {"sessions": engine.saved_sessions(max(1, min(int(limit), 500)), query=q)}

    @app.get("/api/sessions/{session_id}", dependencies=[Depends(auth)])
    def session(session_id: str):
        found = engine.saved_session(session_id) if SESSION_ID.match(session_id) else None
        if found is None:
            raise HTTPException(404, "That conversation is not in the history.")
        return found

    @app.get("/api/sessions/{session_id}/export", dependencies=[Depends(auth)])
    def export_session(session_id: str, format: str = "md", thinking: bool = False):
        from vesper import export

        if format not in export.FORMATS:
            raise HTTPException(400, "The format must be md or html.")
        db = engine.history_db()
        row = db.get_session(session_id) if db is not None and SESSION_ID.match(session_id) else None
        if row is None:
            raise HTTPException(404, "That conversation is not in the history.")
        text = export.render(row, db.load_messages(row["id"]), format, thinking)
        return {"name": export.file_name(row, format), "text": text}

    @app.delete("/api/sessions/{session_id}", dependencies=[Depends(auth)])
    def delete_session(session_id: str):
        if not SESSION_ID.match(session_id):
            raise HTTPException(400, "That is not a session id.")
        engine.delete_saved_session(session_id)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/sidebar", dependencies=[Depends(auth)])
    async def sidebar_session(request: Request, session_id: str):
        body = await json_body(request)
        db = engine.history_db()
        row = db.get_session(session_id) if db is not None and SESSION_ID.match(session_id) else None
        if row is None:
            raise HTTPException(404, "That conversation is not in the history.")
        if not isinstance(body, dict) or not body or set(body) - {"pinned", "archived", "unread", "completed", "section", "position"}:
            raise HTTPException(400, "Send valid sidebar settings.")
        for key, value in body.items():
            if key in ("pinned", "archived", "unread", "completed") and type(value) is not bool:
                raise HTTPException(400, f"{key} must be true or false.")
            if key == "section" and (not isinstance(value, str) or len(value) > 80 or any(ord(c) < 32 for c in value)):
                raise HTTPException(400, "Section must be a short single-line name.")
            if key == "position" and (type(value) is not int or not 0 <= value <= 1_000_000):
                raise HTTPException(400, "Invalid position.")
        db.update_sidebar(row["id"], body)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/fork", dependencies=[Depends(auth)])
    def fork_session(session_id: str):
        db = engine.history_db()
        row = db.get_session(session_id) if db is not None and SESSION_ID.match(session_id) else None
        if row is None:
            raise HTTPException(404, "That conversation is not in the history.")
        with engine._sessions_lock:
            if any(entry["session"].id == row["id"] and entry["lock"].locked() for entry in engine._sessions.values()):
                raise HTTPException(409, "Wait for the conversation to finish before forking it.")
            sid = db.fork_session(row["id"])
        return {"id": sid}

    @app.post("/api/sessions/{session_id}/rename", dependencies=[Depends(auth)])
    async def rename_session(request: Request, session_id: str):
        body = await json_body(request)
        title = body.get("title") if isinstance(body, dict) else None
        if not SESSION_ID.match(session_id) or not isinstance(title, str) or not title.strip():
            raise HTTPException(400, "Send a title.")
        engine.rename_chat(session_id, " ".join(title.split())[:80])
        return {"ok": True}

    @app.post("/api/chats/{chat_id}/rewind", dependencies=[Depends(auth)])
    async def rewind_chat(request: Request, chat_id: str):
        body = await json_body(request)
        if not CHAT_ID.match(chat_id) or not isinstance(body, dict):
            raise HTTPException(400, "chat_id must be 1-64 letters, digits, - or _.")
        sid, n, expect, turn = body.get("session_id"), body.get("from_end"), body.get("text"), body.get("turn")
        if turn is not None and (not isinstance(turn, str) or not re.fullmatch(r"vesper-turn-\d{1,20}", turn)):
            raise HTTPException(400, "Bad turn id.")
        if sid is not None and (not isinstance(sid, str) or not SESSION_ID.match(sid)):
            raise HTTPException(400, "Bad session id.")
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            raise HTTPException(400, "from_end must be a number from 0.")
        if expect is not None and not isinstance(expect, str):
            raise HTTPException(400, "text must be a string.")
        return await run_in_threadpool(engine.rewind_chat, chat_id, sid, n, expect, bool(body.get("files")), turn)

    @app.post("/api/chats/{chat_id}/steer", dependencies=[Depends(auth)])
    async def steer_chat(request: Request, chat_id: str):
        body = await json_body(request)
        text = body.get("text") if isinstance(body, dict) else None
        if not CHAT_ID.match(chat_id) or not isinstance(text, str) or not text.strip() or len(text) > MAX_QUESTION_CHARS:
            raise HTTPException(400, "Send {\"text\": \"...\"} for a chat id of 1-64 letters, digits, - or _.")
        return {"accepted": engine.steer_chat(chat_id, text)}

    @app.post("/api/chats/{chat_id}/stop", dependencies=[Depends(auth)])
    def stop_chat(chat_id: str):
        if not CHAT_ID.match(chat_id):
            raise HTTPException(400, "chat_id must be 1-64 letters, digits, - or _.")
        return {"stopped": engine.stop_chat(chat_id)}

    @app.delete("/api/chats/{chat_id}", dependencies=[Depends(auth)])
    def forget_chat(chat_id: str):
        if CHAT_ID.match(chat_id):
            engine.forget_chat(chat_id)
        return {"ok": True}

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    if (WEB_DIR / "assets").is_dir():  # Vite/React build output
        app.mount("/assets", StaticFiles(directory=WEB_DIR / "assets"), name="assets")
    return app
