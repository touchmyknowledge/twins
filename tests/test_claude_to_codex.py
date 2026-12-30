import json
import os
import tomllib

from helpers import HomeTestCase, build_claude, git_init, skill, snapshot, write

from twins import mcp
from twins.hooks import EVENTS
from twins.plan import MARKER


class ClaudeToCodexTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        build_claude(self.home)

    def test_preview_plans_writes_and_changes_no_file(self):
        # Arrange
        before = snapshot(self.home)

        # Act
        code, report = self.twins("migrate", "claude-to-codex")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertTrue(report["writes"])
        self.assertEqual(snapshot(self.home), before)
        self.assertFalse((self.home / ".twins").exists())

    def test_apply_gives_codex_the_claude_instructions_skills_hooks_and_servers(self):
        # Arrange
        codex = self.home / ".codex"

        # Act
        code, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(os.readlink(codex / "AGENTS.md"), str(self.home / ".claude/CLAUDE.md"))
        self.assertEqual((codex / "AGENTS.md").read_text(), "Shared instructions from Claude.\n")
        config = tomllib.loads((codex / "config.toml").read_text())
        self.assertEqual(config["project_doc_fallback_filenames"], ["CLAUDE.md"])
        self.assertEqual(config["mcp_servers"]["files"], {
            "command": "files-server", "args": ["--root", "/srv/a b"],
            "env": {"TOKEN_NAME": "say \"hi\"\\now"}})
        self.assertEqual(config["mcp_servers"]["docs"], {"url": "https://mcp.example.invalid/docs"})
        skills = self.home / ".agents/skills"
        for name, source in [("review", ".claude/skills/review/SKILL.md"),
                             ("tools-format", "plugin-cache/tools/skills/format/SKILL.md"),
                             ("hello", ".claude/commands/hello.md")]:
            with self.subTest(skill=name):
                text = (skills / name / "SKILL.md").read_text()
                self.assertIn(f"name: {name}\n", text)
                self.assertIn(MARKER, text)
                self.assertIn(f"Read `{self.home / source}`", text)
        self.assertIn('description: "Review a change before it ships"', (skills / "review/SKILL.md").read_text())
        hooks = json.loads((codex / "hooks.json").read_text())["hooks"]
        for event, _ in EVENTS:
            with self.subTest(event=event):
                commands = [h["command"] for g in hooks[event] for h in g["hooks"]]
                self.assertEqual(commands, [commands[0]])
                self.assertTrue(commands[0].endswith(f"/.codex/twins/bridge.py {event}"))
        for name in ("bridge.py", "shared.py", "workflow.mjs", "INSTRUCTIONS.md"):
            self.assertTrue((codex / "twins" / name).is_file(), name)
        self.assertTrue((self.home / report["backup"] / "manifest.json").is_file())

    def test_report_lists_permission_rules_and_unmapped_server_keys_as_not_migrated(self):
        # Arrange
        settings = self.home / ".claude/settings.json"

        # Act
        _, report = self.twins("migrate", "claude-to-codex")

        # Assert
        items = [item for item, _ in report["not_migrated"]]
        self.assertIn(f"{settings} permissions.deny: Read(./.env)", items)
        self.assertIn(f"{settings} permissions.allow: Bash(ls:*)", items)
        self.assertIn("MCP server docs: headers", items)

    def test_second_apply_writes_nothing(self):
        # Arrange
        self.twins("migrate", "claude-to-codex", "--apply")
        before = snapshot(self.home)

        # Act
        code, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 0)
        self.assertEqual(report["writes"], [])
        self.assertNotIn("backup", report)
        self.assertEqual(snapshot(self.home), before)

    def test_native_codex_guidance_skill_and_server_are_kept_and_reported(self):
        # Arrange
        guidance = write(self.home / ".codex/AGENTS.md", "Native Codex guidance.\r\n")
        native_skill = write(self.home / ".agents/skills/review/SKILL.md", skill("review", "Native review"))
        write(self.home / ".codex/config.toml", '[mcp_servers.files]\ncommand = "other"\n')
        native_skill_text = native_skill.read_text()

        # Act
        code, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 0)
        conflicts = {path for path, _ in report["conflicts"]}
        self.assertEqual(conflicts, {str(guidance), str(native_skill), "MCP server files"})
        self.assertFalse(guidance.is_symlink())
        self.assertEqual(guidance.read_bytes(), b"Native Codex guidance.\r\n")
        self.assertEqual(native_skill.read_text(), native_skill_text)
        config = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual(config["mcp_servers"]["files"], {"command": "other"})

    def test_existing_fallback_setting_without_claude_md_is_reported_not_edited(self):
        # Arrange
        config = write(self.home / ".codex/config.toml", 'project_doc_fallback_filenames = ["NOTES.md"]\n')

        # Act
        _, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertIn(str(config), {path for path, _ in report["conflicts"]})
        parsed = tomllib.loads(config.read_text())
        self.assertEqual(parsed["project_doc_fallback_filenames"], ["NOTES.md"])

    def test_exit_is_non_zero_only_when_every_migrated_item_is_a_conflict(self):
        # Arrange
        (self.home / ".claude/commands/hello.md").unlink()
        (self.home / ".claude.json").write_text("{}")
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        settings["enabledPlugins"] = {}
        (self.home / ".claude/settings.json").write_text(json.dumps(settings))
        write(self.home / ".codex/AGENTS.md", "Native Codex guidance.\n")
        write(self.home / ".agents/skills/review/SKILL.md", skill("review", "Native review"))
        write(self.home / ".codex/config.toml", 'project_doc_fallback_filenames = ["NOTES.md"]\n')

        # Act
        code, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(len(report["conflicts"]), 3)

    def test_malformed_codex_config_stops_before_any_write(self):
        # Arrange
        write(self.home / ".codex/config.toml", "this is = = not toml\n")
        before = snapshot(self.home)

        # Act
        code, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 2)
        self.assertIsNone(report)
        self.assertIn("not valid TOML", self.last_stderr)
        self.assertEqual(snapshot(self.home), before)
        self.assertFalse((self.home / ".twins").exists())

    def test_project_skills_get_adapters_hidden_from_git_status(self):
        # Arrange
        project = git_init(self.home / "work/example")
        source = write(project / ".claude/skills/deploy/SKILL.md", skill("deploy", "Deploy the service"))

        # Act
        code, _ = self.twins("migrate", "claude-to-codex", "--apply", "--project", str(project))

        # Assert
        self.assertEqual(code, 0)
        adapter = (project / ".agents/skills/deploy/SKILL.md").read_text()
        self.assertIn(f"Read `{source}`", adapter)
        self.assertIn("/.agents/skills/deploy/SKILL.md", (project / ".git/info/exclude").read_text())
        import subprocess
        status = subprocess.run(["git", "-C", str(project), "status", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        self.assertNotIn(".agents", status)

    def test_a_plain_description_continued_on_indented_lines_is_kept_whole(self):
        # Arrange
        write(self.home / ".claude/skills/long/SKILL.md",
              "---\nname: long\ndescription: First part of the text\n  and the second part.\n---\nBody\n")

        # Act
        self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        adapter = (self.home / ".agents/skills/long/SKILL.md").read_text()
        self.assertIn('description: "First part of the text and the second part."', adapter)

    def test_agents_and_commands_without_an_adapter_are_listed_as_not_migrated(self):
        # Arrange
        project = git_init(self.home / "work/example")
        files = [
            write(self.home / ".claude/agents/reviewer.md", "An agent.\n"),
            write(self.home / ".claude/commands/team/deploy.md", "Nested command.\n"),
            write(self.home / "plugin-cache/tools/commands/fmt.md", "Plugin command.\n"),
            write(project / ".claude/commands/release.md", "Project command.\n"),
        ]

        # Act
        _, report = self.twins("migrate", "claude-to-codex", "--project", str(project))

        # Assert
        items = [item for item, _ in report["not_migrated"]]
        for path in files:
            with self.subTest(path=str(path)):
                self.assertIn(str(path), items)
        self.assertNotIn(str(self.home / ".claude/commands/hello.md"), items)

    def test_an_unsupported_mcp_value_is_reported_by_field_and_type_only(self):
        # Arrange
        secret = "made-up-secret"
        with_number = [
            "--token",
            secret,
            8080,
        ]
        with_null = [
            secret,
            None,
        ]
        table = dict(token=secret)
        cases = {
            "args[2] is int, not a string": dict(args=with_number),
            "args is dict, not a string or a list of strings": dict(args=table),
            "env.KEYS is dict, not a string or a list of strings": dict(env=dict(KEYS=table)),
            "env.KEYS[1] is NoneType, not a string": dict(env=dict(KEYS=with_null)),
        }
        for reason, fields in cases.items():
            with self.subTest(reason):
                servers = dict(demo=dict(command="demo", **fields))
                (self.home / ".claude.json").write_text(json.dumps(dict(mcpServers=servers)))

                # Act
                _, report = self.twins("migrate", "claude-to-codex")

                # Assert
                expected = [
                    "MCP server demo",
                    reason,
                ]
                self.assertIn(expected, report["not_migrated"])
                self.assertNotIn(secret, json.dumps(report) + self.last_stderr)

    def get_migrated_servers(self, **servers):
        (self.home / ".claude.json").write_text(json.dumps(dict(mcpServers=servers)))
        _, report = self.twins(
            "migrate",
            "claude-to-codex",
            "--apply",
        )
        config = self.home / ".codex/config.toml"
        return tomllib.loads(config.read_text())["mcp_servers"], report

    def test_a_server_that_can_no_longer_be_converted_keeps_its_earlier_entry(self):
        # Arrange
        good = dict(command="demo", env=dict(PORT="1"))
        cases = {
            "unsupported value": dict(command="demo", env=dict(PORT=1)),
            "unsupported type": dict(type="ws", url="wss://x.invalid"),
            "not an object": None,
        }
        for label, broken in cases.items():
            with self.subTest(label):
                self.get_migrated_servers(demo=good, other=dict(command="old"))

                # Act
                servers, report = self.get_migrated_servers(demo=broken, other=dict(command="new"))
                _, again = self.get_migrated_servers(demo=broken, other=dict(command="new"))
                repaired, clean = self.get_migrated_servers(demo=dict(command="fixed"), other=dict(command="new"))

                # Assert
                self.assertEqual(servers, dict(demo=good, other=dict(command="new")))
                self.assertTrue(any("MCP server demo" in note and "kept" in note for note in report["notes"]))
                self.assertIn("MCP server demo", " ".join(item for item, _ in report["not_migrated"]))
                self.assertEqual(again["writes"], [])
                self.assertEqual(repaired["demo"], dict(command="fixed"))
                self.assertFalse(any("MCP server demo" in note for note in clean["notes"]))

    def test_an_unconvertible_server_without_an_earlier_entry_gets_no_note(self):
        # Arrange
        broken = dict(command="demo", env=dict(PORT=1))

        # Act
        servers, report = self.get_migrated_servers(demo=broken, other=dict(command="a"))

        # Assert
        self.assertEqual(servers, dict(other=dict(command="a")))
        self.assertFalse(any("MCP server demo" in note for note in report["notes"]))

    def test_a_server_removed_from_claude_loses_its_entry(self):
        # Arrange
        self.get_migrated_servers(demo=dict(command="demo"), other=dict(command="a"))

        # Act
        servers, _ = self.get_migrated_servers(other=dict(command="a"))

        # Assert
        self.assertEqual(servers, dict(other=dict(command="a")))

    def test_a_tag_without_its_table_is_removed_and_not_reported_as_kept(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(f'model = "m"\n\n{mcp.TAG}"demo"\n')

        # Act
        _, report = self.get_migrated_servers(demo=dict(type="ws"), other=dict(command="a"))

        # Assert
        self.assertNotIn(f'{mcp.TAG}"demo"', config.read_text())
        self.assertFalse(any("MCP server demo" in note for note in report["notes"]))

    def test_a_kept_entry_in_an_open_file_is_named_even_when_nothing_is_written(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.get_migrated_servers(demo=dict(command="demo", env=dict(KEY="made-up-secret")))
        expected = {
            0o644: True,
            0o600: False,
        }
        for mode, named in expected.items():
            with self.subTest(oct(mode)):
                os.chmod(config, mode)

                # Act
                _, report = self.get_migrated_servers(demo=dict(command="demo", env=dict(KEY=1)))

                # Assert
                self.assertEqual(report["writes"], [])
                self.assertEqual(any("chmod 600" in note for note in report["notes"]), named)
                self.assertNotIn("made-up-secret", json.dumps(report))

    def test_a_missing_claude_state_file_keeps_the_migrated_servers(self):
        # Arrange
        servers, _ = self.get_migrated_servers(demo=dict(command="demo"))
        (self.home / ".claude.json").unlink()

        # Act
        _, report = self.twins(
            "migrate",
            "claude-to-codex",
            "--apply",
        )

        # Assert
        config = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual(config["mcp_servers"], servers)
        self.assertTrue(any(".claude.json" in note and "kept" in note for note in report["notes"]))

    def test_a_missing_claude_state_file_gets_no_note_when_nothing_was_migrated(self):
        # Arrange
        (self.home / ".claude.json").unlink()

        # Act
        _, report = self.twins("migrate", "claude-to-codex")

        # Assert
        self.assertFalse(any(".claude.json" in note for note in report["notes"]))
