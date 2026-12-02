"""The browser tool (browser.py). Offline: a local WebSocket server, a fake browser, and a
real headless browser against a local page when one is installed."""
import base64
import functools
import hashlib
import http.server
import socket
import struct
import sys
import threading

import pytest

from vesper import browser as br
from vesper.workspace import ToolError, Workspace


def _installed_browser():
    """The browser on this machine, looked up with the real home folder (the tests use a fake one)."""
    import os

    try:
        import pwd

        real = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        return br.find_binary()
    old = os.environ.get("HOME")
    os.environ["HOME"] = real
    try:
        return br.find_binary()
    finally:
        if old is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old


REAL_BROWSER = _installed_browser()


# ---------------------------------------------------------------- WebSocket framing
def ws_server(script):
    """A one-connection WebSocket server; `script(conn, seen)` talks to the client."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen: dict = {}

    def run():
        conn, _ = srv.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(4096)
        seen["head"] = head.decode()
        key = next(line.split(": ", 1)[1] for line in seen["head"].split("\r\n") if line.lower().startswith("sec-websocket-key"))
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        conn.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode())
        script(conn, seen)
        conn.close()

    threading.Thread(target=run, daemon=True).start()
    return f"ws://127.0.0.1:{srv.getsockname()[1]}/devtools/page/1", seen


def frame(opcode, payload, fin=True):
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    head += bytes([n]) if n < 126 else bytes([126]) + struct.pack("!H", n) if n < 65536 else bytes([127]) + struct.pack("!Q", n)
    return head + payload


def recv_exact(conn, n):
    data = b""
    while len(data) < n:
        data += conn.recv(n - len(data))
    return data


def read_client_frame(conn):
    b1, b2 = recv_exact(conn, 2)
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", recv_exact(conn, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", recv_exact(conn, 8))[0]
    assert b2 & 0x80, "a client must mask its frames"
    mask = recv_exact(conn, 4)
    data = recv_exact(conn, n)
    return b1 & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def test_websocket_lengths_fragments_pings_and_close():
    big, huge = "x" * 300, "y" * 70000

    def script(conn, seen):
        seen["got"] = [read_client_frame(conn), read_client_frame(conn)]
        conn.sendall(frame(0x1, big.encode()))
        conn.sendall(frame(0x9, b"hi"))                       # a ping between messages
        conn.sendall(frame(0x1, b"part one, ", fin=False))    # a message in two pieces
        conn.sendall(frame(0x0, b"part two"))
        conn.sendall(frame(0x1, huge.encode()))
        seen["pong"] = read_client_frame(conn)
        conn.sendall(frame(0x8, b""))

    url, seen = ws_server(script)
    ws = br.WebSocket(url)
    ws.send("short")
    ws.send(big)
    assert ws.recv() == big
    assert ws.recv() == "part one, part two"
    assert ws.recv() == huge
    with pytest.raises(br.BrowserError):
        ws.recv()
    assert seen["got"] == [(1, b"short"), (1, big.encode())] and seen["pong"] == (0xA, b"hi")
    assert "Origin:" not in seen["head"] and "Upgrade: websocket" in seen["head"]
    ws.close()


# ---------------------------------------------------------------- the tool, with a fake browser
class FakeBrowser:
    def __init__(self):
        self.at, self.calls = "about:blank", []

    def open(self, url):
        self.calls.append(("open", url))
        self.at = url

    def click(self, ref):
        self.calls.append(("click", ref))
        if ref == 9:
            self.at = "https://elsewhere.example/landing"

    def type(self, ref, text):
        self.calls.append(("type", ref, text))

    def back(self):
        self.calls.append(("back",))

    def url(self):
        return self.at

    def snapshot(self, offset=0):
        return f"Page: Fake | {self.at}\n\nhello"


@pytest.fixture
def fake(monkeypatch):
    b = FakeBrowser()
    monkeypatch.setattr(br, "get", lambda: b)
    monkeypatch.setattr(br, "running", lambda: bool(b.calls))
    monkeypatch.setattr(br, "shutdown", lambda: None)
    monkeypatch.setattr(br, "find_binary", lambda: "/fake/chrome")
    return b


def test_the_tool_asks_per_site_and_plan_mode_only_reads(tmp_path, fake):
    asked = []
    ws = Workspace(tmp_path, mode="ask", approve=lambda a: asked.append(a) or "yes", web_open=True)
    tool = next(t for t in ws.tools() if t.name == "browser")
    assert "No page is open" in tool.invoke({"action": "read"})
    assert "Page: Fake | https://localhost:3000" in tool.invoke({"action": "open", "url": "localhost:3000"})
    assert asked[0]["tool"] == "browser" and asked[0]["host"] == "localhost" and asked[0]["kind"] == "web"
    tool.invoke({"action": "click", "target": 2})
    assert len(asked) == 1  # same site: no new question
    ws.approve = lambda a: asked.append(a) or "no"
    out = tool.invoke({"action": "click", "target": 9})  # the click led to another site, which is refused
    assert "declined" in out and asked[-1]["host"] == "elsewhere.example" and fake.calls[-1] == ("open", "about:blank")
    ws.mode = "plan"
    assert "Plan mode" in tool.invoke({"action": "type", "target": 1, "text": "x"})
    assert "action must be" in tool.invoke({"action": "dance"})
    assert "http" in tool.invoke({"action": "open", "url": "file:///etc/passwd"})


def test_no_browser_no_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "find_binary", lambda: None)
    assert "browser" not in [t.name for t in Workspace(tmp_path, web_open=True).tools()]


def test_outside_search_the_browser_stays_on_localhost(tmp_path, fake):
    ws = Workspace(tmp_path, mode="yolo")
    tool = next(t for t in ws.tools() if t.name == "browser")  # for testing local web apps
    assert "Page: Fake | http://localhost:3000" in tool.invoke({"action": "open", "url": "http://localhost:3000"})
    with pytest.raises(ToolError, match="local dev servers"):
        ws.browser("open", "https://example.com")
    out = tool.invoke({"action": "click", "target": 9})  # a link out to the web is left at once
    assert "stays on localhost" in out and fake.calls[-1] == ("open", "about:blank")
    ws.web_open = True  # during /search any site
    assert "example.com" in ws.browser("open", "https://example.com")


# ---------------------------------------------------------------- a real browser, when installed
@pytest.mark.skipif(REAL_BROWSER is None, reason="no Chromium-family browser installed")
@pytest.mark.skipif(sys.platform == "win32", reason="the Windows CI browser never opens its debugging port; not verified on Windows yet")
def test_a_real_browser_reads_clicks_types_and_reports_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("VESPER_BROWSER", REAL_BROWSER)
    (tmp_path / "index.html").write_text(
        "<!doctype html><title>Todo</title><input placeholder='New todo'><button onclick='add()'>Add</button>"
        "<ul id=l></ul><a href='/two.html'>Two</a><script>function add(){const i=document.querySelector('input');"
        "if(!i.value){console.error('empty todo');return}const li=document.createElement('li');li.textContent=i.value;"
        "document.getElementById('l').append(li);i.value=''}"
        "document.querySelector('input').addEventListener('keydown',e=>{if(e.key==='Enter')add()})</script>")
    (tmp_path / "two.html").write_text("<title>Two</title><p>Second page</p><script>null.x</script>")
    handler = functools.partial(type("Quiet", (http.server.SimpleHTTPRequestHandler,), {"log_message": lambda *a: None}),
                                directory=str(tmp_path))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ws = Workspace(tmp_path, mode="yolo", web_open=True)
    tool = next(t for t in ws.tools() if t.name == "browser")
    try:
        page = tool.invoke({"action": "open", "url": f"http://127.0.0.1:{srv.server_port}/"})
        assert page.startswith("Page: Todo |") and '[1] input "New todo"' in page and '[2] button "Add"' in page
        assert "console.error empty todo" in tool.invoke({"action": "click", "target": 2})
        assert "buy milk" in tool.invoke({"action": "type", "target": 1, "text": "buy milk\n"})
        two = tool.invoke({"action": "click", "target": 3})
        assert "Second page" in two and "uncaught TypeError" in two
        assert tool.invoke({"action": "back"}).startswith("Page: Todo")
    finally:
        br.shutdown()
        srv.shutdown()
    assert not br.running()
