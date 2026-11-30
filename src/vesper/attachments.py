"""Files, folders and images the user attaches to a message (terminal `@path`, desktop + button).

Text files and PDFs go into the message as `<file>` blocks, a folder as a `<folder>` listing,
and images as image blocks the model can look at. Images are sent once: after the turn they
are replaced in the history by a short note, so they do not cost tokens on every later turn.

Two more kinds of mention (`mentions`): `@https://...` attaches the page as text, and
`@Name` (or `@Class.method`) attaches the definition of that function, class or type, found
by searching the project's source files.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from pathlib import Path

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024   # what the main providers accept per image
MAX_IMAGES = 8
MAX_FILE_CHARS = 60_000             # per attached file
MAX_TOTAL_CHARS = 200_000           # all attached text in one message
FILE_LINES = 2000
MAX_PAGE_CHARS = 30_000             # per attached web page
MAX_SYMBOL_LINES = 150              # of one definition
MAX_SYMBOLS = 3                     # definitions shown for one name (same name in several files)

URL_MENTION = re.compile(r"(?<![\w/])@(https?://[^\s<>\"']+)")
SYMBOL_MENTION = re.compile(r"(?<![\w/@])@([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)(?![\w/.\-])")
SOURCE_SUFFIXES = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".kts",
                   ".swift", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".scala", ".dart", ".lua",
                   ".ex", ".exs", ".zig", ".vue", ".svelte"}


@dataclass
class Attached:
    blocks: list[str] = field(default_factory=list)   # <file> and <folder> text, appended to the message
    images: list[dict] = field(default_factory=list)  # image content blocks
    names: list[str] = field(default_factory=list)    # what was attached, for the UI
    problems: list[str] = field(default_factory=list)  # "name: why it was left out"

    def message(self, text: str) -> str:
        return text + ("\n\n" + "\n\n".join(self.blocks) if self.blocks else "")


def image_block(data: bytes, mime: str, name: str) -> dict:
    return {"type": "image", "base64": base64.b64encode(data).decode("ascii"), "mime_type": mime,
            "id": f"attachment:{name}"[:200]}


def attach(workspace, refs: list[str], out: Attached | None = None) -> Attached:
    """Reads each path (relative to the working directory, or absolute) into `out`."""
    from vesper.workspace import ToolError

    out = out or Attached()
    used = sum(len(b) for b in out.blocks)
    for ref in refs:
        try:
            path = workspace.resolve(ref)
            label = workspace.rel(path)
            if path.is_dir():
                body = workspace.list_files(str(path), 2)
                block = f'<folder path="{label}">\n{body}\n</folder>'
            elif not path.is_file():
                raise ToolError("not found")
            elif path.suffix.lower() in IMAGE_TYPES:
                if len(out.images) >= MAX_IMAGES:
                    raise ToolError(f"at most {MAX_IMAGES} images per message")
                if path.stat().st_size > MAX_IMAGE_BYTES:
                    raise ToolError("images must be under 5 MB")
                if workspace._is_secret(path):
                    raise ToolError("secret files are never read")
                out.images.append(image_block(path.read_bytes(), IMAGE_TYPES[path.suffix.lower()], label))
                out.names.append(label)
                continue
            else:
                body = workspace.read_file(str(path), 1, FILE_LINES)[:MAX_FILE_CHARS]
                block = f'<file path="{label}">\n{body}\n</file>'
        except ToolError as exc:
            out.problems.append(f"{ref}: {exc}")
            continue
        except OSError as exc:
            out.problems.append(f"{ref}: {exc.strerror or exc}")
            continue
        if used + len(block) > MAX_TOTAL_CHARS:
            out.problems.append(f"{ref}: the message already holds as much attached text as fits")
            continue
        used += len(block)
        out.blocks.append(block)
        out.names.append(label)
    return out


def human_content(text: str, images: list[dict]):
    """The content of the user's message: plain text, or text plus image blocks."""
    return [{"type": "text", "text": text}, *images] if images else text


def without_images(content):
    """Message content with image blocks replaced by a one-line note (sent once, then dropped)."""
    if not isinstance(content, list) or not any(isinstance(b, dict) and b.get("type") in ("image", "image_url")
                                                for b in content):
        return content
    parts = []
    for b in content:
        if isinstance(b, dict) and b.get("type") in ("image", "image_url"):
            name = str(b.get("id", "")).removeprefix("attachment:") or "image"
            parts.append({"type": "text", "text": f"\n[image {name} was shown to you in this message]"})
        else:
            parts.append(b)
    return parts


# ---------------------------------------------------------------- mentions
def _definition_rx(name: str) -> re.Pattern:
    n = re.escape(name)
    keywords = r"(?:def|class|function|func|fn|struct|enum|trait|interface|type|fun|module|protocol|record|object|impl)"
    return re.compile(
        rf"^\s*(?:(?:export|default|public|private|protected|internal|static|async|abstract|final|open|pub(?:\([^)]*\))?|"
        rf"override|sealed|data|inline|extern|unsafe|const)\s+)*"
        rf"(?:{keywords}\s+(?:\([^)]*\)\s*)?{n}\b|(?:const|let|var)\s+{n}\s*[:=])"
        rf"|^{n}\s*(?::[^=]*)?=(?!=)")  # a module-level constant


def _block(lines: list[str], start: int) -> str:
    """The definition starting at `start`: until the code comes back to its indentation."""
    def indent(line: str) -> int:
        return len(line) - len(line.lstrip())

    first = indent(lines[start])
    end = start + 1
    while end < len(lines) and end - start < MAX_SYMBOL_LINES:
        line = lines[end]
        if line.strip() and indent(line) <= first:
            if line.strip()[0] in "})]" or line.strip().startswith("end"):
                end += 1  # the closing brace belongs to it
            break
        end += 1
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[start:end])


def find_symbol(workspace, name: str) -> list[tuple[str, int, str]]:
    """Definitions of `name` in the project's source files: [(path shown, line, code)].

    `Class.method` looks for `method` and prefers files that also define `Class`.
    """
    owner, _, member = name.rpartition(".")
    rx = _definition_rx(member)
    owner_rx = _definition_rx(owner) if owner else None
    budget = [5000]
    found = []
    for path in workspace._walk(workspace.root, budget):
        if path.suffix.lower() not in SOURCE_SUFFIXES:
            continue
        try:
            if path.stat().st_size > 1_000_000:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if member not in text or (owner_rx is not None and owner not in text):
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if rx.search(line):
                if owner_rx is not None and not any(owner_rx.search(x) for x in lines[:i]):
                    continue
                found.append((workspace.rel(path), i + 1, _block(lines, i)))
                if len(found) >= MAX_SYMBOLS:
                    return found
    return found


def mentions(workspace, text: str, out: Attached | None = None, skip: set[str] | frozenset = frozenset()) -> Attached:
    """Attach the web pages (`@https://...`) and code definitions (`@Name`) a message names.

    A name that is a path (`skip`) or has no definition in the project is left alone: `@` is
    also how people mention each other.
    """
    from vesper import webtools as web

    out = out or Attached()
    used = sum(len(b) for b in out.blocks)
    for url in dict.fromkeys(m.group(1).rstrip(".,;:!?)]}") for m in URL_MENTION.finditer(text)):
        try:
            body = web.fetch(url, MAX_PAGE_CHARS)
        except web.WebError as exc:
            out.problems.append(f"{url}: {exc}")
            continue
        block = f'<page url="{url}">\n{body}\n</page>'
        if used + len(block) > MAX_TOTAL_CHARS:
            out.problems.append(f"{url}: the message already holds as much attached text as fits")
            continue
        used += len(block)
        out.blocks.append(block)
        out.names.append(url)
    text_without_urls = URL_MENTION.sub(" ", text)
    for name in dict.fromkeys(m.group(1) for m in SYMBOL_MENTION.finditer(text_without_urls)):
        if name in skip:
            continue
        try:
            if (Path(workspace.root) / name).exists():
                continue  # a file or folder of that name: the path mention already has it
            hits = find_symbol(workspace, name)
        except Exception:  # noqa: BLE001 - a mention must never stop the message
            continue
        for path, line, code in hits:
            block = f'<code path="{path}" line="{line}" symbol="{name}">\n{code}\n</code>'
            if used + len(block) > MAX_TOTAL_CHARS:
                break
            used += len(block)
            out.blocks.append(block)
            out.names.append(f"{name} ({path}:{line})")
    return out
