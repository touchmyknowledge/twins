import json
import os

from helpers import REPO, HomeTestCase, build_claude, build_codex, git_init, write


class CodexHomeTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.codex = self.home / "elsewhere/codex"
        os.environ["CODEX_HOME"] = str(self.codex)

    def test_claude_to_codex_writes_into_codex_home(self):
        # Arrange
        build_claude(self.home)

        # Act
        code, _ = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertTrue((self.codex / "AGENTS.md").is_symlink())
        self.assertTrue((self.codex / "hooks.json").is_file())
        self.assertTrue((self.codex / "twins/bridge.py").is_file())
        self.assertFalse((self.home / ".codex").exists())

    def test_codex_to_claude_reads_codex_home(self):
        # Arrange
        build_codex(self.home)
        self.codex.parent.mkdir(parents=True)
        (self.home / ".codex").rename(self.codex)

        # Act
        code, report = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(os.readlink(self.home / ".claude/CLAUDE.md"), str(self.codex / "AGENTS.md"))
        servers = json.loads((self.home / ".claude.json").read_text())["mcpServers"]
        self.assertIn("search", servers)
        self.assertIn(str(self.codex / "skills/.system"), [item for item, _ in report["not_migrated"]])

    def test_both_bridges_take_project_trust_from_codex_home(self):
        # Arrange
        work = git_init(self.home / "work")
        write(self.codex / "config.toml", f'[projects.{json.dumps(str(work))}]\ntrust_level = "trusted"\n')
        write(work / ".claude/settings.json", json.dumps({"hooks": {"UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": f"touch {self.home / 'claude-project-ran'}"}]}]}}))
        write(work / ".codex/hooks.json", json.dumps({"hooks": {"UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": f"touch {self.home / 'codex-project-ran'}"}]}]}}))
        event = {"session_id": "s1", "cwd": str(work), "prompt": "hi"}
        environment = {"CODEX_HOME": str(self.codex)}

        # Act
        self.run_hook(REPO / "runtime/bridge.py", "UserPromptSubmit", event, environment)
        self.run_hook(REPO / "runtime/reverse_bridge.py", "UserPromptSubmit", event, environment)

        # Assert
        self.assertTrue((self.home / "claude-project-ran").exists())
        self.assertTrue((self.home / "codex-project-ran").exists())
