"""Made-up Claude and Codex setups in a temporary HOME, and a byte-level snapshot of a tree."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from twins.access import PROMPT  # noqa: E402
from twins.cli import main  # noqa: E402

TWINS = REPO / "bin/twins"
ASK = dict(default_tools_approval_mode=PROMPT)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def skill(name, description):
    return f"---\nname: {name}\ndescription: {description}\n---\n\nDo the {name} steps.\n"


def snapshot(root):
    """Every path under root except Twins' own backups, with link targets and file bytes."""
    state = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative.parts[0] == ".twins":
            continue
        if path.is_symlink():
            state[str(relative)] = ("link", os.readlink(path))
        elif path.is_file():
            state[str(relative)] = ("file", path.read_bytes())
        else:
            state[str(relative)] = ("dir", None)
    return state


def build_claude(home):
    claude = home / ".claude"
    write(claude / "CLAUDE.md", "Shared instructions from Claude.\n")
    write(claude / "skills/review/SKILL.md", skill("review", "Review a change before it ships"))
    write(claude / "commands/hello.md", "Say hello to $ARGUMENTS.\n")
    write(claude / "hooks/guard.sh", "cat >/dev/null\necho 'blocked by the Claude guard' >&2\nexit 2\n")
    plugin = home / "plugin-cache/tools"
    write(plugin / "skills/format/SKILL.md", skill("format", "Format the code"))
    write(claude / "plugins/installed_plugins.json",
          json.dumps({"plugins": {"tools@market": [{"installPath": str(plugin)}]}}))
    settings = {
        "model": "example-model",
        "enabledPlugins": {"tools@market": True},
        "permissions": {"deny": ["Read(./.env)"], "allow": ["Bash(ls:*)"]},
        "hooks": {"PreToolUse": [{"matcher": "Write|Edit", "hooks": [
            {"type": "command", "command": f"bash {claude / 'hooks/guard.sh'}"}]}]},
    }
    write(claude / "settings.json", json.dumps(settings, indent=2))
    servers = {
        "files": {"type": "stdio", "command": "files-server", "args": ["--root", "/srv/a b"],
                  "env": {"TOKEN_NAME": "say \"hi\"\\now"}},
        "docs": {"type": "http", "url": "https://mcp.example.invalid/docs", "headers": {"X-Key": "v"}},
    }
    write(home / ".claude.json", json.dumps({"numStartups": 3, "mcpServers": servers}, indent=2))


def build_codex(home):
    codex = home / ".codex"
    write(codex / "AGENTS.md", "Shared instructions from Codex.\n")
    write(home / ".agents/skills/lint/SKILL.md", skill("lint", "Lint the tree"))
    write(codex / "skills/.system/builtin/SKILL.md", skill("builtin", "Bundled with Codex"))
    write(codex / "hook.sh", "cat >/dev/null\necho 'blocked by the Codex guard' >&2\nexit 2\n")
    hooks = {"hooks": {"PreToolUse": [{"matcher": "apply_patch", "hooks": [
        {"type": "command", "command": f"bash {codex / 'hook.sh'}"}]}]}}
    write(codex / "hooks.json", json.dumps(hooks, indent=2))
    write(codex / "config.toml", "\n".join([
        'model = "example-model"',
        'approval_policy = "on-request"',
        'sandbox_mode = "workspace-write"',
        "",
        "[mcp_servers.search]",
        'command = "search-server"',
        'args = ["serve"]',
        "startup_timeout_sec = 20",
        "[mcp_servers.search.env]",
        'MODE = "fast"',
        "[mcp_servers.search.tools.query]",
        'approval_mode = "approve"',
        "",
    ]))


def git_init(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


class HomeTestCase(unittest.TestCase):
    copy_env = True

    def setUp(self):
        self.environment = mock.patch.dict(os.environ)
        self.environment.start()
        os.environ.pop("CODEX_HOME", None)
        self.temporary = tempfile.mkdtemp(prefix="twins-test-")
        self.home = Path(self.temporary).resolve() / "home"
        self.home.mkdir()

    def tearDown(self):
        shutil.rmtree(self.temporary)
        self.environment.stop()

    def twins(self, *args):
        """Run the real CLI in-process; return (exit code, report JSON or None)."""
        import contextlib
        import io

        stdout, stderr = io.StringIO(), io.StringIO()
        arguments = [*args, "--home", str(self.home)]
        if self.copy_env and args[0] == "migrate":
            arguments.append("--copy-env")
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(arguments + ["--json"])
        text = stdout.getvalue()
        self.last_stderr = stderr.getvalue()
        return code, (json.loads(text) if text.strip() else None)

    def run_hook(self, script, event_name, event, extra_env=None):
        env = dict(os.environ, HOME=str(self.home))
        env.pop("CODEX_HOME", None)
        env.update(extra_env or {})
        result = subprocess.run([sys.executable, str(script), event_name], input=json.dumps(event),
                                capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {}
