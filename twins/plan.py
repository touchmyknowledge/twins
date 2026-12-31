"""Collect the writes, conflicts and report items of one migration without touching any file."""

from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
from pathlib import Path

MARKER = "<!-- twins-managed -->"
LEGACY_MARKER = "<!-- codex-claude-compat -->"
RUNTIME = Path(__file__).resolve().parent.parent / "runtime"
FALLBACK = f"# {MARKER}\nproject_doc_fallback_filenames = [\"CLAUDE.md\"]\n\n"
TWINS_BRIDGES = ("/twins/bridge.py", "/twins/reverse_bridge.py")
BRIDGE_PATHS = (*TWINS_BRIDGES, "/claude-compat/")


@dataclass(frozen=True)
class Link:
    target: Path


def state_of(path):
    """What is at `path` now: a link target, a file digest, or None."""
    if path.is_symlink():
        return ("link", os.readlink(path))
    if path.is_file():
        return ("file", hashlib.sha256(path.read_bytes()).hexdigest())
    return None


def codex_home(home):
    """Codex reads CODEX_HOME when it is set, else ~/.codex; Twins follows the same rule."""
    return Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else home / ".codex"


def is_bridge_command(command):
    return any(part in command for part in BRIDGE_PATHS)


def is_twins_bridge(command):
    return any(part in command for part in TWINS_BRIDGES)


def load_runtime_shared():
    spec = importlib.util.spec_from_file_location("twins_runtime_shared", RUNTIME / "shared.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_json(path, default):
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text())
    except ValueError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def get_json_text(data):
    """JSON as the user reads it; a text cut inside a character, which UTF-8 cannot hold, is escaped."""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        text.encode()
    except UnicodeEncodeError:
        return json.dumps(data, indent=2) + "\n"
    return text


class Plan:
    def __init__(self, home, direction):
        self.home = home
        self.direction = direction
        self.writes = {}
        self.read_states = {}
        self.in_place = set()
        self.conflicts = []
        self.not_migrated = []
        self.requires_source = []
        self.notes = []
        self.infrastructure = set()
        self.private = set()
        self.copies_env = False

    def current_text(self, path):
        if path in self.writes:
            return self.writes[path]
        return path.read_text() if path.is_file() else None

    def mark_private(self, path):
        """The file can hold secrets: create it closed, and say so when an existing one is open to others."""
        self.private.add(path)
        if path.is_file() and path.stat().st_mode & 0o077:
            self.note(f"{path} can hold MCP secrets and other users can access it; Twins keeps its mode. "
                      f"To close it: chmod 600 {path}")

    def is_planned(self, path):
        return path in self.writes or path in self.in_place

    def write(self, path, content):
        """Plan a text write unless the file already holds the text; never write through a link."""
        if path.is_symlink() or (path.exists() and not path.is_file()):
            self.conflict(path, "is a link or not a regular file; Twins does not write through it")
            return False
        if path.is_file() and path.read_text() == content:
            self.writes.pop(path, None)
            self.in_place.add(path)
            return True
        self.planned(path, content)
        return True

    def planned(self, path, content):
        """Record the write and, once, the state the plan saw, so apply can refuse a changed file."""
        self.read_states.setdefault(path, state_of(path))
        self.writes[path] = content

    def write_json(self, path, data):
        if path.is_file() and read_json(path, None) == data:
            self.in_place.add(path)
            return True
        return self.write(path, get_json_text(data))

    def link(self, path, target):
        if path.is_symlink() and os.readlink(path) == str(target):
            self.in_place.add(path)
            return
        if path.is_symlink() or path.exists():
            self.conflict(path, f"exists; kept instead of linking to {target}")
            return
        self.planned(path, Link(target))

    def conflict(self, path, reason):
        self.conflicts.append((str(path), reason))

    def skip(self, item, reason):
        self.not_migrated.append((str(item), reason))

    def needs_source(self, item, reason):
        self.requires_source.append((str(item), reason))

    def note(self, text):
        self.notes.append(text)

    def has_nothing_applicable(self):
        """True when every migrated item was a conflict; Twins' own runtime files do not count."""
        applied = (set(self.writes) | self.in_place) - self.infrastructure
        return bool(self.conflicts) and not applied

    def summary(self):
        return {
            "direction": self.direction,
            "writes": [
                {"path": str(path), "action": self.action(path, content), **self.link_target(content)}
                for path, content in self.writes.items()
            ],
            "in_place": len(self.in_place),
            "conflicts": [list(item) for item in self.conflicts],
            "not_migrated": [list(item) for item in self.not_migrated],
            "requires_source": [list(item) for item in self.requires_source],
            "notes": list(self.notes),
        }

    @staticmethod
    def action(path, content):
        if isinstance(content, Link):
            return "link"
        return "update" if path.exists() else "create"

    @staticmethod
    def link_target(content):
        return {"target": str(content.target)} if isinstance(content, Link) else {}
