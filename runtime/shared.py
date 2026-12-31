"""Locate the user's live Claude sources without copying plugin implementations."""

import json
import os
from pathlib import Path
import re
import subprocess
import tomllib

# The limit of the SessionStart context that Twins asks Codex for; Codex counts 4 bytes as one token.
SESSION_START_TOKENS = 40000
BYTES_PER_TOKEN = 4


def plugin_root(home, identifier):
    root = home / ".claude/plugins"
    registry = root / "installed_plugins.json"
    installed = json.loads(registry.read_text()).get("plugins", {}).get(identifier, [])
    if not installed:
        raise FileNotFoundError(identifier)
    plugin, marketplace = identifier.split("@", 1)
    known_file = root / "known_marketplaces.json"
    known = json.loads(known_file.read_text()) if known_file.exists() else {}
    source = known.get(marketplace, {}).get("source", {})
    if source.get("source") == "directory":
        directory = Path(source["path"]).expanduser()
        manifest = directory / ".claude-plugin/marketplace.json"
        for item in json.loads(manifest.read_text()).get("plugins", []):
            if item.get("name") == plugin and isinstance(item.get("source"), str):
                candidate = (directory / item["source"]).resolve()
                if candidate.is_dir():
                    return candidate
    return Path(installed[0]["installPath"])


def project_roots(cwd):
    current = Path(cwd).resolve()
    roots = [current]
    try:
        result = subprocess.run(["git", "-C", str(current), "rev-parse", "--show-toplevel",
                                 "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return roots
    if result.returncode == 0:
        lines = result.stdout.splitlines()
        roots.append(Path(lines[0]).resolve())
        if len(lines) > 1 and Path(lines[1]).name == ".git":
            roots.append(Path(lines[1]).resolve().parent)
    return list(dict.fromkeys(roots))


def memory_folders(home, cwd):
    paths = [home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root)) / "memory"
             for root in project_roots(cwd)]
    return [path for path in dict.fromkeys(paths) if path.is_dir()]


def codex_home(home):
    return Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else home / ".codex"


def trusted_project(home, cwd):
    config_path = codex_home(home) / "config.toml"
    if not config_path.is_file():
        return False
    projects = tomllib.loads(config_path.read_text()).get("projects", {})
    return any(projects.get(str(root), {}).get("trust_level") == "trusted" for root in project_roots(cwd))
