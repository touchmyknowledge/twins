import json
import subprocess
import tomllib

from helpers import HomeTestCase, build_claude, build_codex, write

SECRET = "made-up-secret"
BRIDGES = {
    "claude-to-codex": (".codex/hooks.json", ".codex/twins/bridge.py"),
    "codex-to-claude": (".claude/settings.json", ".claude/twins/reverse_bridge.py"),
}


class RollbackAfterEditsTests(HomeTestCase):
    def migrate(self, direction):
        code, _ = self.twins(
            "migrate",
            direction,
            "--apply",
        )
        self.assertEqual(code, 0, self.last_stderr)

    def edit_json(self, path, change):
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def get_commands(self, path):
        groups = json.loads(path.read_text()).get("hooks", {}).values()
        return [hook["command"] for event in groups for group in event for hook in group["hooks"]]

    def test_no_hook_points_at_a_removed_bridge(self):
        for direction, (settings_name, bridge_name) in BRIDGES.items():
            for has_own_settings in (True, False):
                with self.subTest(f"{direction}, settings before: {has_own_settings}"):
                    # Arrange
                    self.tearDown()
                    self.setUp()
                    settings, bridge = self.home / settings_name, self.home / bridge_name
                    if has_own_settings:
                        write(settings, json.dumps(dict(hooks=dict(Stop=[dict(hooks=[dict(command="echo before")])]))))
                    self.migrate(direction)
                    mine = dict(hooks=[dict(type="command", command="echo mine")])
                    self.edit_json(settings, lambda data, mine=mine: data["hooks"]["Stop"].append(mine))

                    # Act
                    code, result = self.twins("rollback")

                    # Assert
                    self.assertEqual(code, 0, self.last_stderr)
                    self.assertEqual(result["cleaned"], [str(settings)])
                    self.assertFalse(bridge.exists())
                    expected = ["echo before", "echo mine"] if has_own_settings else ["echo mine"]
                    self.assertEqual(self.get_commands(settings), expected)

    def test_an_edited_codex_config_loses_only_what_twins_added(self):
        # Arrange
        build_claude(self.home)
        config = write(self.home / ".codex/config.toml", '# mine\nmodel = "old"\n')
        self.migrate("claude-to-codex")
        edited = config.read_text().replace('"old"', '"new"') + '\n[mcp_servers.mine]\ncommand = "m"\n'
        config.write_text(edited)

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertIn(str(config), result["cleaned"])
        self.assertTrue(config.read_text().startswith('# mine\nmodel = "new"\n'), config.read_text())
        self.assertNotIn("twins-managed", config.read_text())
        self.assertEqual(
            tomllib.loads(config.read_text()),
            dict(model="new", mcp_servers=dict(mine=dict(command="m"))),
        )

    def test_an_edited_claude_state_file_loses_only_the_servers_twins_added(self):
        # Arrange
        build_codex(self.home)
        state = write(self.home / ".claude.json", json.dumps(dict(mcpServers=dict(old=dict(command="o")))))
        config = self.home / ".codex/config.toml"
        config.write_text(config.read_text() + f'[mcp_servers.changed]\ncommand = "c"\nenv = {{ K = "{SECRET}" }}\n')
        self.migrate("codex-to-claude")

        def change(data):
            data["numStartups"] = 7
            data["mcpServers"]["mine"] = dict(command="m")
            data["mcpServers"]["changed"]["command"] = "changed-by-user"

        self.edit_json(state, change)

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn(str(state), result["cleaned"])
        self.assertEqual(result["kept"], [str(state)])
        data = json.loads(state.read_text())
        self.assertEqual(data["numStartups"], 7)
        self.assertEqual(sorted(data["mcpServers"]), sorted(("old", "mine", "changed")))
        self.assertEqual(data["mcpServers"]["changed"]["command"], "changed-by-user")

    def test_a_bridge_stays_while_an_unreadable_settings_file_can_still_name_it(self):
        for direction, (settings_name, bridge_name) in BRIDGES.items():
            with self.subTest(direction):
                # Arrange
                self.tearDown()
                self.setUp()
                settings, bridge = self.home / settings_name, self.home / bridge_name
                self.migrate(direction)
                broken = settings.read_text() + "// a note\n"
                settings.write_text(broken)

                # Act
                code, result = self.twins("rollback")

                # Assert
                self.assertEqual(code, 1)
                self.assertIn(str(settings), result["kept"])
                self.assertIn(str(bridge), result["kept"])
                self.assertEqual(settings.read_text(), broken)
                run = subprocess.run(
                    ["python3", str(bridge), "Stop"],
                    input="{}",
                    capture_output=True,
                    text=True,
                    env=dict(HOME=str(self.home), PATH="/usr/bin:/bin:/opt/homebrew/bin"),
                )
                self.assertNotEqual(run.returncode, 2, run.stderr)

    def test_a_rollback_of_a_second_apply_keeps_the_hooks_of_the_first(self):
        # Arrange
        build_claude(self.home)
        settings, bridge = (self.home / name for name in BRIDGES["claude-to-codex"])
        self.migrate("claude-to-codex")
        self.edit_json(settings, lambda data: data["hooks"].pop("Stop"))
        self.migrate("claude-to-codex")
        self.edit_json(settings, lambda data: data["hooks"].update(Extra=[]))
        before = settings.read_text()

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(result["kept"], [str(settings)])
        self.assertEqual(settings.read_text(), before)
        self.assertTrue(bridge.is_file())

    def test_the_edited_file_is_saved_before_twins_cleans_it(self):
        # Arrange
        settings = write(self.home / ".codex/hooks.json", '{"hooks": {}}')
        self.migrate("claude-to-codex")
        self.edit_json(settings, lambda data: data.update(note="mine"))
        edited = settings.read_text()

        # Act
        _, result = self.twins("rollback")

        # Assert
        saved = [path for path in (self.home / ".twins/backups").rglob("*.before-rollback")]
        self.assertEqual([path.read_text() for path in saved], [edited])
        self.assertEqual(saved[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(settings.read_text()), dict(hooks={}, note="mine"))
        self.assertEqual(result["kept"], [])

    def test_a_kept_bridge_goes_when_the_rollback_is_repeated_after_a_repair(self):
        for direction, (settings_name, bridge_name) in BRIDGES.items():
            with self.subTest(direction):
                # Arrange
                self.tearDown()
                self.setUp()
                settings, bridge = self.home / settings_name, self.home / bridge_name
                self.migrate(direction)
                good = settings.read_text()
                settings.write_text(good + "// a note\n")
                _, first = self.twins("rollback")
                self.edit_json(write(settings, good), lambda data: data.update(note="mine"))

                # Act
                code, _ = self.twins(
                    "rollback",
                    "--backup",
                    first["backup"],
                )

                # Assert
                self.assertEqual(code, 0, self.last_stderr)
                self.assertEqual(json.loads(settings.read_text()), dict(note="mine"))
                self.assertFalse(bridge.exists())

    def test_a_handler_added_to_the_group_of_twins_stays(self):
        # Arrange
        settings = self.home / ".codex/hooks.json"
        self.migrate("claude-to-codex")
        mine = dict(type="command", command="echo mine")
        self.edit_json(settings, lambda data: data["hooks"]["Stop"][0]["hooks"].append(mine))

        # Act
        self.twins("rollback")

        # Assert
        self.assertEqual(self.get_commands(settings), ["echo mine"])

    def test_a_tool_approval_given_in_codex_does_not_keep_a_server_of_twins(self):
        # Arrange
        build_claude(self.home)
        config = self.home / ".codex/config.toml"
        self.migrate("claude-to-codex")
        config.write_text(config.read_text() + '[mcp_servers.files.tools.read]\napproval_mode = "approve"\n')

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(result["cleaned"], [str(config)])
        self.assertNotIn("mcp_servers", config.read_text())
