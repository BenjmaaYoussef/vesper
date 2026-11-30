"""@https://... and @Name mentions (attachments.mentions). Offline."""
from vesper import attachments as att
from vesper import tui
from vesper import webtools as web
from vesper.workspace import Workspace


def project(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "parse.py").write_text(
        "LIMIT = 10\n\n\nclass Parser:\n    def run(self, x):\n        return x\n\n    def other(self):\n        pass\n\n\n"
        "def parse(text):\n    '''Split it.'''\n    return text.split()\n\n\ndef after():\n    pass\n")
    (root / "src" / "app.ts").write_text(
        "export async function loadUser(id: string) {\n  const r = await fetch(id)\n  return r\n}\n\nconst other = 1\n")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "dep.js").write_text("function parse() {}\n")  # ignored folder
    return Workspace(root)


def test_definitions_are_found_across_languages(tmp_path):
    ws = project(tmp_path)
    [(path, line, code)] = att.find_symbol(ws, "parse")
    assert (path, line) == ("src/parse.py", 12) and code == "def parse(text):\n    '''Split it.'''\n    return text.split()"
    [(_, _, code)] = att.find_symbol(ws, "loadUser")
    assert code.startswith("export async function loadUser") and code.endswith("}")
    [(_, line, code)] = att.find_symbol(ws, "Parser.run")
    assert line == 5 and code == "    def run(self, x):\n        return x"
    assert att.find_symbol(ws, "LIMIT")[0][1] == 1
    assert att.find_symbol(ws, "Nothing") == [] and att.find_symbol(ws, "Other.run") == []


def test_mentions_attach_pages_and_code_and_leave_people_alone(tmp_path, monkeypatch):
    ws = project(tmp_path)
    monkeypatch.setattr(web, "_get", lambda url, headers=None, data=None: ("text/html", "<p>Docs page</p>"))
    out = att.mentions(ws, "Read @https://example.com/docs. Then fix @parse, ask @alice, see @src/parse.py")
    assert out.names == ["https://example.com/docs", "parse (src/parse.py:12)"]
    assert '<page url="https://example.com/docs">\nDocs page\n</page>' in out.blocks[0]
    assert out.blocks[1].startswith('<code path="src/parse.py" line="12" symbol="parse">')

    def down(url, headers=None, data=None):
        raise web.WebError("Could not reach it")

    monkeypatch.setattr(web, "_get", down)
    assert att.mentions(ws, "@https://example.com/x").problems == ["https://example.com/x: Could not reach it"]


def test_the_terminal_attaches_mentions_with_paths(tmp_path, monkeypatch):
    ws = project(tmp_path)
    printed = []
    console = type("C", (), {"print": lambda self, t: printed.append(t.plain)})()
    text, images = tui.attach_mentions(ws, "compare @src/parse.py with @loadUser", console)
    assert '<file path="src/parse.py">' in text and 'symbol="loadUser"' in text and images == []
    assert any("loadUser (src/app.ts:1)" in p for p in printed)
    assert tui.attach_mentions(ws, "hello @bob", console) == ("hello @bob", [])
