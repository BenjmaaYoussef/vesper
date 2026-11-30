"""The browser tool: a headless Chromium-family browser the agent can open, read and click.

Standard library only. Vesper starts an installed Chrome, Chromium, Edge or Brave (or the
Chrome for Testing that Playwright downloads) with a fresh temporary profile, so no cookies
or logins of the user's are ever in it, and talks to it over the Chrome DevTools Protocol
with a small WebSocket client of its own.

Each page read returns its visible text, the elements that can be clicked or typed in as
numbered references ([3] button "Save"), and the console errors, failed requests and
uncaught exceptions since the last step: what a coding agent needs to check a web app.

Only http and https pages open. The browser closes after IDLE_S seconds without use, when
the turn is stopped, and when Vesper exits.
"""
from __future__ import annotations

import atexit
import base64
import glob
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

START_TIMEOUT_S = 30
LOAD_TIMEOUT_S = 15
SETTLE_S = 0.6           # after a load, for pages that keep rendering with JavaScript
IDLE_S = 300             # close the browser after this long unused
MAX_TEXT = 6000          # characters of page text in one reply
MAX_ITEMS = 120          # numbered elements in one reply
MAX_PROBLEMS = 20


class BrowserError(Exception):
    pass


# ---------------------------------------------------------------- finding a browser
def _candidates() -> list[str]:
    home = Path.home()
    if sys.platform == "darwin":
        apps = ["Google Chrome", "Chromium", "Microsoft Edge", "Brave Browser", "Google Chrome for Testing"]
        found = [f"{root}/{a}.app/Contents/MacOS/{a}" for a in apps for root in ("/Applications", str(home / "Applications"))]
        caches = [home / "Library/Caches/ms-playwright"]
        pattern = "chromium-*/chrome-mac*/*.app/Contents/MacOS/*"
    elif os.name == "nt":
        found = []
        for base in filter(None, (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                                  os.environ.get("LOCALAPPDATA"))):
            found += [rf"{base}\Google\Chrome\Application\chrome.exe", rf"{base}\Microsoft\Edge\Application\msedge.exe",
                      rf"{base}\Chromium\Application\chrome.exe", rf"{base}\BraveSoftware\Brave-Browser\Application\brave.exe"]
        caches = [Path(os.environ.get("LOCALAPPDATA", home)) / "ms-playwright"]
        pattern = r"chromium-*\chrome-win*\chrome.exe"
    else:
        found = [shutil.which(n) or "" for n in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                                                 "microsoft-edge", "brave-browser")]
        caches = [home / ".cache/ms-playwright"]
        pattern = "chromium-*/chrome-linux*/chrome"
    for cache in caches:  # newest Playwright download last, so an installed browser wins
        found += sorted(glob.glob(str(cache / pattern)))[::-1]
    return [f for f in found if f]


def _last_line(path: Path) -> str:
    """The browser's last error line, for a message when it does not start."""
    try:
        lines = [ln.strip() for ln in path.read_text(errors="replace").splitlines() if ln.strip()]
    except OSError:
        return ""
    return lines[-1][:300] if lines else ""


def find_binary() -> str | None:
    """The browser to start: VESPER_BROWSER, else the first Chromium-family browser found."""
    wanted = os.environ.get("VESPER_BROWSER")
    if wanted:
        return wanted if Path(wanted).is_file() else None
    return next((c for c in _candidates() if Path(c).is_file() and os.access(c, os.X_OK)), None)


# ---------------------------------------------------------------- WebSocket (RFC 6455), client side
class WebSocket:
    def __init__(self, url: str, timeout: float = 10):
        parts = urllib.parse.urlsplit(url)
        self.sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        # No Origin header: Chrome refuses DevTools connections from origins it was not told about.
        request = (f"GET {path} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(request.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise BrowserError("the browser closed the connection")
            head += chunk
        head, _, self._buf = head.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status + b" ":
            raise BrowserError(f"the browser refused the connection: {status.decode(errors='replace')}")
        self.sock.settimeout(None)
        self._send_lock = threading.Lock()

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise BrowserError("the browser closed the connection")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(head + mask + body)

    def send(self, text: str) -> None:
        self._frame(0x1, text.encode("utf-8"))

    def recv(self) -> str:
        """The next whole text message. Answers pings; raises BrowserError when closed."""
        parts: list[bytes] = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise BrowserError("the browser closed the connection")
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            parts.append(payload)
            if fin:
                return b"".join(parts).decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------- the page script
SNAPSHOT_JS = r"""(() => {
  const sel = 'a[href],button,input:not([type=hidden]),textarea,select,summary,[role=button],[role=link],' +
              '[role=checkbox],[role=tab],[role=menuitem],[role=option],[contenteditable=""],[contenteditable=true],[onclick]';
  document.querySelectorAll('[data-vesper-ref]').forEach(e => e.removeAttribute('data-vesper-ref'));
  const items = [];
  for (const el of document.querySelectorAll(sel)) {
    if (items.length >= MAX_ITEMS) break;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    if (r.width < 1 || r.height < 1 || s.visibility === 'hidden' || s.display === 'none') continue;
    const n = items.length + 1;
    el.setAttribute('data-vesper-ref', String(n));
    const tag = el.tagName.toLowerCase(), type = el.getAttribute('type') || '';
    const label = (el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') ||
                   el.getAttribute('title') || el.getAttribute('name') || el.getAttribute('alt') || '')
                   .trim().replace(/\s+/g, ' ').slice(0, 80);
    const kind = el.getAttribute('role') || (tag === 'input' ? 'input' + (type ? ':' + type : '') : tag === 'a' ? 'link' : tag);
    let extra = '';
    if (tag === 'a') extra = el.getAttribute('href') || '';
    else if ((tag === 'input' || tag === 'textarea' || tag === 'select') && el.value) extra = 'value=' + String(el.value).slice(0, 40);
    if (el.checked) extra += ' checked';
    if (el.disabled) extra += ' disabled';
    items.push([n, kind, label, extra.trim()]);
  }
  const text = (document.body ? document.body.innerText : '').replace(/\n{3,}/g, '\n\n').trim();
  return JSON.stringify({url: location.href, title: document.title, text, items});
})()""".replace("MAX_ITEMS", str(MAX_ITEMS))


# ---------------------------------------------------------------- the browser
class Browser:
    """One headless browser with one page. Thread-safe for one caller at a time."""

    def __init__(self, binary: str):
        self.binary = binary
        self.proc: subprocess.Popen | None = None
        self.profile = ""
        self.ws: WebSocket | None = None
        self._next = 0
        self._waiting: dict[int, dict] = {}
        self._lock = threading.Lock()
        self.problems: list[str] = []
        self.loaded = threading.Event()
        self.used = time.monotonic()
        self.closed = False

    # ----- process
    def start(self) -> None:
        self.profile = tempfile.mkdtemp(prefix="vesper-browser-")
        args = [self.binary, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self.profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
                "--disable-background-networking", "--mute-audio", "--window-size=1280,900",
                "--use-mock-keychain", "--password-store=basic", "about:blank"]
        posix = os.name == "posix"
        errors = Path(self.profile) / "vesper-stderr.log"
        try:
            with open(errors, "wb") as err:
                self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                             start_new_session=posix,
                                             **({} if posix else {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}))
        except OSError as exc:
            raise BrowserError(f"could not start the browser: {exc.strerror or exc}") from None
        port_file = Path(self.profile) / "DevToolsActivePort"
        end = time.monotonic() + START_TIMEOUT_S
        exited = None
        while not (port_file.is_file() and port_file.read_text().strip()):
            if self.proc.poll() is not None and exited is None:
                exited = time.monotonic()  # a launcher may hand off to another process: give it a moment
            if time.monotonic() > end or (exited is not None and time.monotonic() - exited > 3):
                why = _last_line(errors)
                code = self.proc.poll()
                self.close()
                detail = f" (exit code {code})" if code is not None else f" within {START_TIMEOUT_S} s"
                raise BrowserError(f"the browser did not start{detail}" + (f": {why}" if why else ""))
            time.sleep(0.05)
        port = int(port_file.read_text().split()[0])
        targets = []
        while time.monotonic() < end and not targets:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as resp:
                    targets = [t for t in json.loads(resp.read()) if t.get("type") == "page"]
            except (OSError, ValueError):
                time.sleep(0.1)
        if not targets:
            self.close()
            raise BrowserError("the browser has no page to drive")
        self.ws = WebSocket(targets[0]["webSocketDebuggerUrl"])
        threading.Thread(target=self._reader, daemon=True, name="vesper-browser").start()
        for domain in ("Page", "Runtime", "Network", "Log"):
            self.call(f"{domain}.enable")

    def close(self) -> None:
        self.closed = True
        if self.ws is not None:
            self.ws.close()
            self.ws = None
        if self.proc is not None and self.proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(self.proc.pid, signal.SIGKILL)
                else:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)], capture_output=True, check=False)
            except (OSError, ProcessLookupError):
                self.proc.kill()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
        for slot in list(self._waiting.values()):
            slot["event"].set()

    # ----- protocol
    def _reader(self) -> None:
        try:
            while self.ws is not None:
                msg = json.loads(self.ws.recv())
                if "id" in msg:
                    slot = self._waiting.get(msg["id"])
                    if slot is not None:
                        slot["reply"] = msg
                        slot["event"].set()
                else:
                    self._event(msg.get("method", ""), msg.get("params") or {})
        except (BrowserError, OSError, ValueError, AttributeError):
            for slot in list(self._waiting.values()):
                slot["event"].set()

    def _event(self, method: str, p: dict) -> None:
        note = None
        if method == "Page.loadEventFired":
            self.loaded.set()
        elif method == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails") or {}
            note = "uncaught " + str((d.get("exception") or {}).get("description") or d.get("text") or "exception").split("\n")[0]
        elif method == "Runtime.consoleAPICalled" and p.get("type") in ("error", "assert"):
            note = "console.error " + " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args") or [])
        elif method == "Log.entryAdded" and (p.get("entry") or {}).get("level") == "error":
            e = p["entry"]
            note = f"{e.get('source', 'log')} error: {e.get('text', '')} {e.get('url', '')}".strip()
        elif method == "Network.loadingFailed" and not p.get("canceled"):
            note = f"request failed: {p.get('errorText', '')} ({p.get('type', '')})"
        if note and "/favicon.ico" in note:
            return  # every page without an icon asks for one: noise
        if note and len(self.problems) < MAX_PROBLEMS:
            self.problems.append(note[:300])

    def call(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        ws = self.ws
        if ws is None:
            raise BrowserError("the browser is not running")
        with self._lock:
            self._next += 1
            rid = self._next
            slot = {"event": threading.Event(), "reply": None}
            self._waiting[rid] = slot
        try:
            ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
            if not slot["event"].wait(timeout) or slot["reply"] is None:
                raise BrowserError(f"the browser did not answer {method}")
            reply = slot["reply"]
            if "error" in reply:
                raise BrowserError(str(reply["error"].get("message", reply["error"])))
            return reply.get("result") or {}
        except OSError as exc:
            raise BrowserError(f"lost the browser: {exc}") from None
        finally:
            self._waiting.pop(rid, None)

    def evaluate(self, expression: str):
        result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
        if result.get("exceptionDetails"):
            raise BrowserError(str(result["exceptionDetails"].get("text", "the page script failed")))
        return (result.get("result") or {}).get("value")

    def _settle(self, waited_for_load: bool) -> None:
        if waited_for_load:
            self.loaded.wait(LOAD_TIMEOUT_S)
        end = time.monotonic() + LOAD_TIMEOUT_S
        while time.monotonic() < end:
            try:
                if self.evaluate("document.readyState") == "complete":
                    break
            except BrowserError:
                pass
            time.sleep(0.1)
        time.sleep(SETTLE_S)

    # ----- actions
    def url(self) -> str:
        try:
            return str(self.evaluate("location.href") or "")
        except BrowserError:
            return ""

    def open(self, url: str) -> None:
        self.loaded.clear()
        result = self.call("Page.navigate", {"url": url}, timeout=LOAD_TIMEOUT_S + 5)
        if result.get("errorText"):
            raise BrowserError(f"could not open {url}: {result['errorText']}")
        self._settle(True)

    def back(self) -> None:
        self.loaded.clear()
        self.evaluate("history.back()")
        time.sleep(0.25)
        self._settle(False)

    def _center(self, ref: int) -> tuple[float, float]:
        box = self.evaluate(f"""(() => {{ const el = document.querySelector('[data-vesper-ref="{int(ref)}"]');
            if (!el) return null; el.scrollIntoView({{block: 'center', inline: 'center'}});
            const r = el.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; }})()""")
        if not box:
            raise BrowserError(f"there is no element [{ref}] on the page now; read the page again for fresh numbers")
        return float(box[0]), float(box[1])

    def click(self, ref: int) -> None:
        x, y = self._center(ref)
        self.loaded.clear()
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})
        time.sleep(0.25)
        self._settle(False)

    def type(self, ref: int, text: str) -> None:
        """Replace the element's content with `text`; a final newline presses Enter."""
        self._center(ref)
        ok = self.evaluate(f"""(() => {{ const el = document.querySelector('[data-vesper-ref="{int(ref)}"]');
            if (!el) return false; el.focus(); if (el.select) el.select();
            else if (el.isContentEditable) document.execCommand('selectAll'); return true; }})()""")
        if not ok:
            raise BrowserError(f"there is no element [{ref}] on the page now; read the page again")
        body = text.rstrip("\n")
        key = {"key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8}
        if body:
            self.call("Input.insertText", {"text": body})
        else:  # clear the field
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", **key})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", **key})
        if text.endswith("\n"):
            self.loaded.clear()
            enter = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": "\r", **enter})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", **enter})
            time.sleep(0.25)
        self._settle(False)

    def snapshot(self, offset: int = 0) -> str:
        """The page as the agent reads it: title, address, text, numbered elements, problems."""
        data = json.loads(self.evaluate(SNAPSHOT_JS) or "{}")
        text = str(data.get("text") or "")
        part = text[offset: offset + MAX_TEXT]
        left = len(text) - offset - len(part)
        lines = [f"Page: {data.get('title') or '(no title)'} | {data.get('url', '')}", ""]
        lines.append(part or "(no visible text)")
        if left > 0:
            lines.append(f"... ({left} more characters; read with offset={offset + len(part)})")
        items = data.get("items") or []
        if items:
            lines += ["", "Elements (pass the number as target):"]
            for n, kind, label, extra in items:
                lines.append(f"[{n}] {kind}" + (f' "{label}"' if label else "") + (f" ({extra})" if extra else ""))
        problems, self.problems = self.problems, []
        if problems:
            lines += ["", "Errors since the last step:"] + [f"- {p}" for p in problems]
        return "\n".join(lines)


# ---------------------------------------------------------------- one browser per process
_browser: Browser | None = None
_browser_lock = threading.Lock()


def get() -> Browser:
    """The running browser, started on first use."""
    global _browser
    with _browser_lock:
        if _browser is None or _browser.closed or (_browser.proc is not None and _browser.proc.poll() is not None):
            binary = find_binary()
            if binary is None:
                raise BrowserError("no Chrome, Chromium, Edge or Brave is installed (or set VESPER_BROWSER)")
            if _browser is not None:
                _browser.close()
            _browser = Browser(binary)
            _browser.start()
            threading.Thread(target=_watch_idle, args=(_browser,), daemon=True, name="vesper-browser-idle").start()
        _browser.used = time.monotonic()
        return _browser


def running() -> bool:
    return _browser is not None and not _browser.closed


def _watch_idle(b: Browser) -> None:
    while not b.closed:
        time.sleep(5)
        if time.monotonic() - b.used > IDLE_S:
            with _browser_lock:
                if _browser is b:
                    _shutdown_locked()
            return


def _shutdown_locked() -> None:
    global _browser
    if _browser is not None:
        _browser.close()
        _browser = None


def shutdown() -> None:
    with _browser_lock:
        _shutdown_locked()


atexit.register(shutdown)
