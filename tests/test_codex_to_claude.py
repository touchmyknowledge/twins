import json
import os

from helpers import HomeTestCase, build_codex, git_init, skill, snapshot, write

from twins.hooks import EVENTS
from twins.plan import MARKER


class CodexToClaudeTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        build_codex(self.home)
        write(self.home / ".claude/settings.json", json.dumps({"model": "example-model"}))
        write(self.home / ".claude.json", json.dumps({"numStartups": 3, "mcpServers": {}}))

    def test_preview_changes_no_file(self):
        # Arrange
        before = snapshot(self.home)

        # Act
        code, report = self.twins("migrate", "codex-to-claude")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertTrue(report["writes"])
        self.assertEqual(snapshot(self.home), before)

    def test_apply_gives_claude_the_codex_instructions_skills_hooks_and_servers(self):
        # Arrange
        claude = self.home / ".claude"

        # Act
        code, _ = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(os.readlink(claude / "CLAUDE.md"), str(self.home / ".codex/AGENTS.md"))
        adapter = (claude / "skills/lint/SKILL.md").read_text()
        self.assertIn("name: lint\n", adapter)
        self.assertIn(MARKER, adapter)
        self.assertIn(f"Read `{self.home / '.agents/skills/lint/SKILL.md'}`", adapter)
        self.assertFalse((claude / "skills/builtin").exists())
        settings = json.loads((claude / "settings.json").read_text())
        self.assertEqual(settings["model"], "example-model")
        for event, _ in EVENTS:
            with self.subTest(event=event):
                commands = [h["command"] for g in settings["hooks"][event] for h in g["hooks"]]
                self.assertEqual(len(commands), 1)
                self.assertTrue(commands[0].endswith(f"/.claude/twins/reverse_bridge.py {event}"))
                self.assertNotIn("additionalContextLimit", settings["hooks"][event][0]["hooks"][0])
        self.assertTrue((claude / "twins/reverse_bridge.py").is_file())
        state = json.loads((self.home / ".claude.json").read_text())
        self.assertEqual(state["numStartups"], 3)
        self.assertEqual(state["mcpServers"]["search"], {
            "type": "stdio", "command": "search-server", "args": ["serve"], "env": {"MODE": "fast"}})

    def test_report_lists_codex_permissions_as_not_migrated(self):
        # Arrange
        write(self.home / ".codex/rules/default.rules", 'prefix_rule(pattern=["rm"], decision="forbidden")\n')

        # Act
        _, report = self.twins("migrate", "codex-to-claude")

        # Assert
        items = [item for item, _ in report["not_migrated"]]
        self.assertIn("config.toml approval_policy", items)
        self.assertIn("config.toml sandbox_mode", items)
        self.assertIn("MCP server search: tools.query.approval_mode = approve", items)
        self.assertIn("MCP server search: startup_timeout_sec", items)
        self.assertIn(str(self.home / ".codex/rules/default.rules"), items)
        self.assertIn(str(self.home / ".codex/skills/.system"), items)

    def test_second_apply_writes_nothing(self):
        # Arrange
        self.twins("migrate", "codex-to-claude", "--apply")
        before = snapshot(self.home)

        # Act
        code, report = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(code, 0)
        self.assertEqual(report["writes"], [])
        self.assertEqual(snapshot(self.home), before)

    def test_native_claude_guidance_skill_and_server_are_kept_and_reported(self):
        # Arrange
        guidance = write(self.home / ".claude/CLAUDE.md", "Native Claude guidance.\n")
        native = write(self.home / ".claude/skills/lint/SKILL.md", skill("lint", "Native lint"))
        write(self.home / ".claude.json", json.dumps({"mcpServers": {"search": {"command": "other"}}}))
        write(self.home / ".agents/skills/format/SKILL.md", skill("format", "Format the tree"))

        # Act
        code, report = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(code, 0)
        self.assertTrue((self.home / ".claude/skills/format/SKILL.md").is_file())
        conflicts = {path for path, _ in report["conflicts"]}
        self.assertEqual(conflicts, {str(guidance), str(native), "MCP server search"})
        self.assertEqual(guidance.read_text(), "Native Claude guidance.\n")
        self.assertEqual(native.read_text(), skill("lint", "Native lint"))
        servers = json.loads((self.home / ".claude.json").read_text())["mcpServers"]
        self.assertEqual(servers, {"search": {"command": "other"}})

    def test_project_with_only_agents_md_gets_a_claude_md_that_imports_it(self):
        # Arrange
        project = git_init(self.home / "work/example")
        write(project / "AGENTS.md", "Project rules for Codex.\n")
        source = write(project / ".agents/skills/ship/SKILL.md", skill("ship", "Ship it"))

        # Act
        code, _ = self.twins("migrate", "codex-to-claude", "--apply", "--project", str(project))

        # Assert
        self.assertEqual(code, 0)
        self.assertEqual((project / "CLAUDE.md").read_text(), f"{MARKER}\n@AGENTS.md\n")
        self.assertIn(f"Read `{source}`", (project / ".claude/skills/ship/SKILL.md").read_text())
        exclude = (project / ".git/info/exclude").read_text()
        self.assertIn("/CLAUDE.md", exclude.splitlines())
        self.assertIn("/.claude/skills/ship/SKILL.md", exclude.splitlines())

    def test_project_with_its_own_claude_md_keeps_it(self):
        # Arrange
        project = git_init(self.home / "work/example")
        write(project / "AGENTS.md", "Project rules for Codex.\n")
        native = write(project / "CLAUDE.md", "Project rules for Claude.\n")

        # Act
        _, report = self.twins("migrate", "codex-to-claude", "--apply", "--project", str(project))

        # Assert
        self.assertIn(str(native), {path for path, _ in report["conflicts"]})
        self.assertEqual(native.read_text(), "Project rules for Claude.\n")

    def test_exit_is_non_zero_when_every_migrated_item_is_a_conflict(self):
        # Arrange
        write(self.home / ".claude/CLAUDE.md", "Native Claude guidance.\n")
        write(self.home / ".claude/skills/lint/SKILL.md", skill("lint", "Native lint"))
        write(self.home / ".claude.json", json.dumps({"mcpServers": {"search": {"command": "other"}}}))

        # Act
        code, report = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(len(report["conflicts"]), 3)

    def test_a_server_disabled_in_codex_is_not_added_to_claude(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        config.write_text(config.read_text() + '\n[mcp_servers.off]\ncommand = "off-server"\nenabled = false\n')

        # Act
        _, report = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        servers = json.loads((self.home / ".claude.json").read_text())["mcpServers"]
        self.assertNotIn("off", servers)
        self.assertIn(["MCP server off", "disabled in Codex, not migrated"], report["not_migrated"])

    def test_a_claude_server_with_an_empty_env_counts_as_the_same_server(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        config.write_text('[mcp_servers.plain]\ncommand = "plain-server"\n')
        write(self.home / ".claude.json", json.dumps({"mcpServers": {
            "plain": {"type": "stdio", "command": "plain-server", "env": {}}}}))

        # Act
        _, report = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(report["conflicts"], [])
