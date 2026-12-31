import json
import tomllib

from helpers import ASK, HomeTestCase, build_claude, build_codex, write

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
                self.run_hook(
                    bridge,
                    "Stop",
                    dict(session_id="s", cwd=str(self.home)),
                )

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

    def write_servers(self, **servers):
        write(self.home / ".claude.json", json.dumps(dict(mcpServers=servers)))
        self.migrate("claude-to-codex")

    def test_a_server_the_apply_only_changed_goes_back_to_its_earlier_entry(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="old", env=dict(A="1")))
        approval = '[mcp_servers.db.tools.read]\napproval_mode = "approve"\n'
        config.write_text(config.read_text() + approval)
        self.write_servers(db=dict(command="new"), added=dict(command="a"))
        config.write_text('model = "mine"\n' + config.read_text())

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        data = tomllib.loads(config.read_text())
        tools = dict(read=dict(approval_mode="approve"))
        self.assertEqual(data["mcp_servers"], dict(db=dict(command="old", env=dict(A="1"), tools=tools, **ASK)))
        self.assertEqual(data["model"], "mine")

    def test_a_backup_of_an_older_twins_reports_the_servers_it_cannot_remove(self):
        # Arrange
        build_codex(self.home)
        self.write_servers(db=dict(command="d"))
        files = {
            "claude-to-codex": self.home / ".codex/config.toml",
            "codex-to-claude": self.home / ".claude.json",
        }
        self.migrate("codex-to-claude")
        files["codex-to-claude"].write_text(files["codex-to-claude"].read_text() + "\n")
        files["claude-to-codex"].write_text(files["claude-to-codex"].read_text() + "# mine\n")
        for manifest in (self.home / ".twins/backups").glob("*/manifest.json"):
            self.edit_json(manifest, lambda data: [entry.pop("written", None) for entry in data["entries"]])
        for direction in ("codex-to-claude", "claude-to-codex"):
            with self.subTest(direction):
                # Act
                code, result = self.twins("rollback")

                # Assert
                self.assertEqual(code, 1)
                self.assertIn(str(files[direction]), result["kept"])

    def test_a_changed_file_in_another_encoding_is_kept_and_does_not_stop_the_rollback(self):
        # Arrange
        build_claude(self.home)
        self.migrate("claude-to-codex")
        adapter = self.home / ".agents/skills/review/SKILL.md"
        config = self.home / ".codex/config.toml"
        for path in (adapter, config):
            path.write_bytes(b"caf\xe9\n")

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1, self.last_stderr)
        self.assertEqual(sorted(result["kept"]), sorted((str(adapter), str(config))))
        self.assertFalse((self.home / ".codex/twins/bridge.py").exists())

    def test_windows_line_ends_of_the_user_stay(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d"))
        edited = (config.read_text() + '[mcp_servers.mine]\ncommand = "m"\n').replace("\n", "\r\n").encode()
        config.write_bytes(edited)

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(config.read_bytes(), b'[mcp_servers.mine]\r\ncommand = "m"\r\n')
        saved = next((self.home / ".twins/backups").rglob("*.before-rollback"))
        self.assertEqual(saved.read_bytes(), edited)

    def test_a_command_the_user_added_to_a_handler_of_twins_stays_with_its_bridge(self):
        # Arrange
        settings, bridge = (self.home / name for name in BRIDGES["claude-to-codex"])
        self.migrate("claude-to-codex")

        def change(data):
            data["hooks"]["Stop"][0]["hooks"][0]["command"] += "; echo mine"

        self.edit_json(settings, change)

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(len(self.get_commands(settings)), 1)
        self.assertTrue(self.get_commands(settings)[0].endswith("; echo mine"))
        self.assertTrue(bridge.is_file())
        self.assertIn(str(settings), result["kept"])

    def test_a_backup_of_an_older_twins_leaves_an_edited_handler_and_its_bridge(self):
        # Arrange
        settings, bridge = (self.home / name for name in BRIDGES["claude-to-codex"])
        self.migrate("claude-to-codex")

        def change(data):
            data["hooks"]["Stop"][0]["hooks"][0]["command"] += "; echo mine"

        self.edit_json(settings, change)
        for manifest in (self.home / ".twins/backups").glob("*/manifest.json"):
            self.edit_json(manifest, lambda data: [entry.pop("written", None) for entry in data["entries"]])
        edited = settings.read_text()

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(settings.read_text(), edited)
        self.assertTrue(bridge.is_file())
        self.assertIn(str(settings), result["kept"])

    def test_the_limit_of_a_skill_stays_with_an_adapter_the_user_changed(self):
        # Arrange
        text = "---\nname: deploy\ndescription: Deploy\ndisable-model-invocation: true\n---\nx\n"
        write(self.home / ".claude/skills/deploy/SKILL.md", text)
        self.migrate("claude-to-codex")
        adapter = self.home / ".agents/skills/deploy/SKILL.md"
        adapter.write_text(adapter.read_text() + "Mine.\n")

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn("allow_implicit_invocation: false", (adapter.parent / "agents/openai.yaml").read_text())

    def test_a_repeated_rollback_leaves_a_finished_file_alone(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d"))
        migrated = config.read_text()
        config.write_text(migrated + "# mine\n")
        _, first = self.twins("rollback")
        config.write_text(migrated + "# mine again\n")

        # Act
        code, result = self.twins(
            "rollback",
            "--backup",
            first["backup"],
        )

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertIn(str(config), result["already"])
        self.assertEqual(config.read_text(), migrated + "# mine again\n")

    def test_the_setting_of_twins_goes_when_the_user_wrote_right_under_it(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.migrate("claude-to-codex")
        config.write_text(config.read_text().rstrip("\n") + '\nmodel = "mine"\n')

        # Act
        self.twins("rollback")

        # Assert
        self.assertEqual(config.read_text(), 'model = "mine"\n')

    def test_a_tool_setting_that_is_no_approval_keeps_the_server(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d"))
        config.write_text(config.read_text() + "[mcp_servers.db.tools.read]\noutput_token_limit = 5\n")

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(tomllib.loads(config.read_text())["mcp_servers"]["db"]["tools"], dict(read=dict(output_token_limit=5)))

    def set_rules(self, **rules):
        write(self.home / ".claude/settings.json", json.dumps(dict(permissions=rules)))

    def test_every_change_of_an_apply_goes_back_in_an_edited_config(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        servers = {name: dict(command=name) for name in ("limited", "changed", "gone", "same")}
        self.write_servers(**servers)
        approval = '[mcp_servers.gone.tools.read]\napproval_mode = "approve"\n'
        text = config.read_text().replace('command = "changed"\n', 'command = "changed"\n# a note\n') + approval
        config.write_text(text)
        before = tomllib.loads(text)
        self.set_rules(deny=["mcp__limited__write"])
        servers.pop("gone")
        self.write_servers(**dict(servers, changed=dict(command="other"), new=dict(command="new")))
        config.write_text('model = "mine"\n' + config.read_text())

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, result)
        after = config.read_text()
        self.assertEqual(tomllib.loads(after), dict(before, model="mine"))
        self.assertEqual(after.count("# a note"), 1)
        for name in ("limited", "changed", "gone", "same"):
            self.assertEqual(after.count(f'# twins-managed mcp_servers "{name}"\n'), 1)

    def test_a_server_the_user_touched_after_the_apply_stays_and_is_reported(self):
        cases = {
            "limited": 'disabled_tools = ["write", "mine"]',
            "changed": 'command = "by-user"',
        }
        for name, line in cases.items():
            with self.subTest(name):
                # Arrange
                self.tearDown()
                self.setUp()
                config = self.home / ".codex/config.toml"
                self.write_servers(limited=dict(command="limited"), changed=dict(command="changed"))
                self.set_rules(deny=["mcp__limited__write"])
                self.write_servers(limited=dict(command="limited"), changed=dict(command="other"))
                old = 'disabled_tools = ["write"]' if name == "limited" else 'command = "other"'
                config.write_text(config.read_text().replace(old, line))

                # Act
                code, result = self.twins("rollback")

                # Assert
                self.assertEqual(code, 1)
                self.assertIn(str(config), result["kept"])
                self.assertIn(line, config.read_text())

    def test_a_file_that_holds_the_applied_text_again_is_rolled_back_again(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d"))
        migrated = config.read_text()
        _, first = self.twins("rollback")
        write(config, migrated)

        # Act
        _, result = self.twins(
            "rollback",
            "--backup",
            first["backup"],
        )

        # Assert
        self.assertIn(str(config), result["removed"])
        self.assertFalse(config.exists())

    def test_the_old_connection_comes_back_with_all_its_settings(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(web=dict(type="http", url="https://a.invalid"))
        own = 'tools.read.approval_mode = "prompt"\n[mcp_servers.web.http_headers]\nKey = "v"\n'
        config.write_text(config.read_text() + own)
        before = tomllib.loads(config.read_text())
        self.write_servers(web=dict(type="http", url="https://b.invalid"))
        config.write_text('model = "mine"\n' + config.read_text())

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(tomllib.loads(config.read_text()), dict(before, model="mine"))

    def test_a_handler_with_another_interpreter_is_of_the_user(self):
        # Arrange
        settings, bridge = (self.home / name for name in BRIDGES["claude-to-codex"])
        self.migrate("claude-to-codex")

        def change(data):
            handler = data["hooks"]["Stop"][0]["hooks"][0]
            handler["command"] = "/my/python " + handler["command"].split(" ", 1)[1]

        self.edit_json(settings, change)

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual([command.split(" ")[0] for command in self.get_commands(settings)], ["/my/python"])
        self.assertTrue(bridge.is_file())

    def test_the_setting_of_an_earlier_apply_stays(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.migrate("claude-to-codex")
        config.write_text(config.read_text().rstrip("\n") + '\nmodel = "mine"\n')
        self.write_servers(db=dict(command="d"))
        config.write_text(config.read_text().replace('"mine"', '"other"'))

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(tomllib.loads(config.read_text()), dict(project_doc_fallback_filenames=["CLAUDE.md"], model="other"))

    def test_a_limit_added_by_a_second_apply_stays_with_the_skill(self):
        # Arrange
        source = self.home / ".claude/skills/deploy/SKILL.md"
        write(source, "---\nname: deploy\ndescription: Deploy\n---\nx\n")
        self.migrate("claude-to-codex")
        write(source, "---\nname: deploy\ndescription: Deploy\ndisable-model-invocation: true\n---\nx\n")
        self.migrate("claude-to-codex")
        adapter = self.home / ".agents/skills/deploy"

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(result["kept"], [str(adapter / "agents/openai.yaml")])
        self.assertTrue((adapter / "SKILL.md").is_file())

    def test_the_written_copy_is_closed_to_other_users(self):
        # Act
        self.write_servers(db=dict(command="d"))

        # Assert
        copies = list((self.home / ".twins/backups").rglob("*.written"))
        self.assertEqual({path.stat().st_mode & 0o777 for path in copies}, {0o600})
        self.assertEqual(len(copies), 2)

    def test_a_restored_entry_without_a_final_newline_leaves_valid_toml(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d", args=["old"]))
        config.write_text(config.read_text().rstrip("\n"))
        self.write_servers(db=dict(command="d", args=["new"]))
        config.write_text(config.read_text() + '[profiles.x]\nmodel = "m"\n')

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        data = tomllib.loads(config.read_text())
        self.assertEqual((data["mcp_servers"]["db"]["args"], data["profiles"]), (["old"], dict(x=dict(model="m"))))

    def test_a_text_that_utf8_cannot_hold_does_not_stop_the_rollback(self):
        # Arrange
        build_codex(self.home)
        state = write(self.home / ".claude.json", "{}")
        self.migrate("codex-to-claude")
        data = json.loads(state.read_text())
        state.write_text(json.dumps(dict(data, cut="\ud83d")))

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(json.loads(state.read_text()), dict(cut="\ud83d"))

    def test_a_server_the_user_removed_leaves_nothing_to_check(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d"))
        config.write_text(config.read_text().split("# twins-managed mcp_servers")[0] + 'model = "m"\n')

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(config.read_text(), 'model = "m"\n')

    def test_a_changed_setting_of_twins_is_reported(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d"))
        config.write_text(config.read_text().replace("# <!-- twins-managed -->\n", ""))

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn(str(config), result["kept"])

    def test_the_reason_for_a_kept_file_is_given(self):
        # Arrange
        config = self.home / ".codex/config.toml"
        self.write_servers(db=dict(command="d"))
        config.write_text(config.read_text() + "broken = \n")

        # Act
        _, result = self.twins("rollback")

        # Assert
        self.assertEqual(result["problems"], [f"{config}: Twins could not take its parts out (TOMLDecodeError)"])

    def test_a_handler_the_user_changed_in_any_part_stays_with_its_bridge(self):
        def set_timeout(group):
            group["hooks"][0]["timeout"] = 99

        def set_matcher(group):
            group["matcher"] = "x"

        def set_home(group):
            command = group["hooks"][0]["command"]
            group["hooks"][0]["command"] = command.replace(str(self.home), "$HOME")

        for direction, (settings_name, bridge_name) in BRIDGES.items():
            for change in (set_timeout, set_matcher, set_home):
                with self.subTest(f"{direction} {change.__name__}"):
                    # Arrange
                    self.tearDown()
                    self.setUp()
                    settings, bridge = self.home / settings_name, self.home / bridge_name
                    self.migrate(direction)
                    self.edit_json(settings, lambda data, change=change: change(data["hooks"]["Stop"][0]))
                    edited = json.loads(settings.read_text())["hooks"]["Stop"]

                    # Act
                    code, result = self.twins("rollback")

                    # Assert
                    self.assertEqual(code, 1)
                    self.assertEqual(json.loads(settings.read_text())["hooks"], dict(Stop=edited))
                    self.assertTrue(bridge.is_file())
                    self.assertIn(str(settings), result["kept"])

    def test_a_limit_set_by_the_apply_stays_and_a_lifted_one_comes_back(self):
        text = "---\nname: deploy\ndescription: Deploy\n{}---\nx\n"
        flag = "disable-model-invocation: true\n"
        for label, flags in dict(set=(flag, "", flag), lifted=(flag, "")).items():
            with self.subTest(label):
                # Arrange
                self.tearDown()
                self.setUp()
                adapter = self.home / ".agents/skills/deploy"
                for value in flags:
                    write(self.home / ".claude/skills/deploy/SKILL.md", text.format(value))
                    self.migrate("claude-to-codex")
                write(adapter / "SKILL.md", (adapter / "SKILL.md").read_text() + "Mine.\n")

                # Act
                self.twins("rollback")

                # Assert
                self.assertIn("allow_implicit_invocation: false", (adapter / "agents/openai.yaml").read_text())
