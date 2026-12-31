import json
import os
import tomllib
from unittest import mock

from helpers import ASK, HomeTestCase, git_init, skill, write

ASK_LINE = 'default_tools_approval_mode = "prompt"\n'
READ_ONLY_POLICY = "policy:\n  allow_implicit_invocation: false\n"


class AccessTestCase(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.config = self.home / ".codex/config.toml"
        self.state = self.home / ".claude.json"
        self.settings = self.home / ".claude/settings.json"

    def get_report(self, direction="claude-to-codex"):
        code, report = self.twins(
            "migrate",
            direction,
            "--apply",
        )
        self.assertNotEqual(code, 2, self.last_stderr)
        return report

    def get_servers(self):
        return tomllib.loads(self.config.read_text()).get("mcp_servers", {})

    def write_claude(self, permissions=None, servers=("files",), **settings):
        entries = {name: dict(command=name) for name in servers}
        write(self.state, json.dumps(dict(mcpServers=entries)))
        write(self.settings, json.dumps(dict(settings, permissions=permissions or {})))


class ClaudeRestrictionTests(AccessTestCase):
    def test_a_denied_server_is_not_migrated(self):
        for rule in ("mcp__files", "mcp__files__*", "mcp__*", "mcp__fil*", "mcp__files_*", "*"):
            with self.subTest(rule):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude(dict(deny=[rule]))

                # Act
                report = self.get_report()

                # Assert
                self.assertEqual(self.get_servers(), {})
                expected = [
                    "MCP server files",
                    "a deny rule of Claude blocks it; not migrated",
                ]
                self.assertIn(expected, report["not_migrated"])

    def test_a_deny_rule_that_codex_cannot_express_stops_the_server(self):
        for rule in ("mcp__files__get_*", "mcp__files__write(path:/x)"):
            with self.subTest(rule):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude(dict(deny=[rule]))

                # Act
                report = self.get_report()

                # Assert
                self.assertEqual(self.get_servers(), {})
                self.assertIn("MCP server files", [item for item, _ in report["not_migrated"]])

    def test_denied_tools_are_disabled_in_codex(self):
        # Arrange
        self.write_claude(dict(deny=["mcp__files__write", "mcp__files__delete", "mcp__other__x", "Bash(rm:*)"]))

        # Act
        self.get_report()
        again = self.get_report()

        # Assert
        self.assertEqual(self.get_servers()["files"], dict(command="files", disabled_tools=["delete", "write"], **ASK))
        self.assertEqual(again["writes"], [])

    def test_a_rule_with_a_pattern_for_the_server_reaches_every_server(self):
        # Arrange
        self.write_claude(dict(deny=["mcp__*__delete", "mcp__o*__drop"], ask=["mcp__f*__read"]), servers=("files", "other"))

        # Act
        self.get_report()

        # Assert
        expected = dict(
            files=dict(command="files", disabled_tools=["delete"], default_tools_approval_mode="prompt"),
            other=dict(command="other", disabled_tools=["delete", "drop"], **ASK),
        )
        self.assertEqual(self.get_servers(), expected)

    def test_the_same_server_of_the_user_in_codex_is_a_conflict_until_it_has_the_limits(self):
        cases = {
            "without the limit": ("", True),
            "with the limit": ('disabled_tools = ["other", "write"]\n', False),
        }
        for label, (limit, is_conflict) in cases.items():
            with self.subTest(label):
                # Arrange
                text = f'[mcp_servers.files]\ncommand = "files"\n{limit}'
                write(self.config, text)
                self.write_claude(dict(deny=["mcp__files__write"]))

                # Act
                report = self.get_report()

                # Assert
                self.assertIn(text, self.config.read_text())
                self.assertEqual("MCP server files" in [item for item, _ in report["conflicts"]], is_conflict)

    def test_a_server_of_the_user_in_codex_that_claude_denies_is_a_conflict(self):
        # Arrange
        write(self.config, '[mcp_servers.files]\ncommand = "own"\n')
        self.write_claude(dict(deny=["mcp__files"]))

        # Act
        report = self.get_report()

        # Assert
        self.assertIn("MCP server files", [item for item, _ in report["conflicts"]])

    def test_an_earlier_entry_gets_new_limits_when_the_server_cannot_be_converted(self):
        for label, broken in {"value": dict(command="files", env=dict(PORT=1)), "type": dict(type="ws")}.items():
            with self.subTest(label):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude()
                self.get_report()
                self.write_claude(dict(deny=["mcp__files__drop"]))
                write(self.state, json.dumps(dict(mcpServers=dict(files=broken))))

                # Act
                self.get_report()
                again = self.get_report()

                # Assert
                self.assertEqual(self.get_servers()["files"], dict(command="files", disabled_tools=["drop"], **ASK))
                self.assertEqual(again["writes"], [])

    def test_a_limit_that_no_rule_asks_for_any_more_stays_and_is_named(self):
        # Arrange
        self.write_claude(dict(deny=["mcp__files__write"]))
        self.get_report()
        self.write_claude()

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(self.get_servers()["files"]["disabled_tools"], ["write"])
        self.assertTrue(any("disabled_tools" in note and "files" in note for note in report["notes"]))

    def test_an_allowlist_with_commands_or_addresses_needs_more_than_a_name(self):
        by_name = dict(serverName="files")
        cases = {
            "command elsewhere": ([by_name, dict(serverCommand=["other"])], dict(command="files"), False),
            "command here": ([dict(serverCommand=["files", "x"])], dict(command="files", args=["x"]), True),
            "only an address": ([by_name, dict(serverUrl="https://x.invalid/*")], dict(command="files"), True),
            "address elsewhere": ([by_name, dict(serverUrl="https://x.invalid/*")], dict(type="http", url="https://y.invalid"), False),
            "address without a path": ([dict(serverUrl="https://X.invalid")], dict(type="http", url="https://x.INVALID/api"), True),
            "path elsewhere": ([dict(serverUrl="https://x.invalid/a")], dict(type="http", url="https://x.invalid/b"), False),
            "bracketed address": ([dict(serverUrl="http://[::1]:80/*")], dict(type="http", url="http://[::1]:80/a"), True),
        }
        for label, (allowed, server, is_migrated) in cases.items():
            with self.subTest(label):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude(allowedMcpServers=allowed)
                write(self.state, json.dumps(dict(mcpServers=dict(files=server))))

                # Act
                self.get_report()

                # Assert
                self.assertEqual("files" in self.get_servers(), is_migrated)

    def test_a_malformed_limit_stops_the_run_instead_of_being_ignored(self):
        for settings in (dict(permissions=dict(deny="mcp__files")), dict(permissions=[]), dict(deniedMcpServers={}), dict(deniedMcpServers=["files"]),
                         dict(deniedMcpServers=[dict(name="files")]), dict(deniedMcpServers=[dict(serverCommand="files")]),
                         dict(permissions=dict(ask=[7]))):
            with self.subTest(str(settings)):
                # Arrange
                self.write_claude()
                write(self.settings, json.dumps(settings))

                # Act
                code, _ = self.twins(
                    "migrate",
                    "claude-to-codex",
                    "--apply",
                )

                # Assert
                self.assertEqual(code, 2)
                self.assertIn("nothing was changed", self.last_stderr)
                self.assertFalse(self.config.exists())

    def test_a_malformed_server_beside_a_command_list_is_only_skipped(self):
        # Arrange
        self.write_claude(deniedMcpServers=[dict(serverCommand=["x"])])
        write(self.state, json.dumps(dict(mcpServers=dict(files=dict(command="files", args=None), ok=dict(command="ok")))))

        # Act
        self.get_report()

        # Assert
        self.assertEqual(self.get_servers(), dict(ok=dict(command="ok", **ASK)))

    def test_an_ask_rule_makes_codex_ask_for_every_tool_of_the_server(self):
        for rule in ("mcp__files", "mcp__files__*", "mcp__files__write", "mcp__files__get_*", "mcp__*"):
            with self.subTest(rule):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude(dict(ask=[rule], allow=["mcp__files__read"]), servers=("files",))

                # Act
                self.get_report()

                # Assert
                expected = dict(command="files", default_tools_approval_mode="prompt")
                self.assertEqual(self.get_servers()["files"], expected)

    def test_a_name_that_only_starts_the_same_is_another_server(self):
        # Arrange
        rules = dict(deny=["mcp__files", "mcp__myself__x"], ask=["mcp__files__x"])
        self.write_claude(rules, servers=("files2", "my"))

        # Act
        self.get_report()

        # Assert
        self.assertEqual(self.get_servers(), dict(files2=dict(command="files2", **ASK), my=dict(command="my", **ASK)))

    def test_a_server_name_is_compared_the_way_claude_writes_it_in_a_rule(self):
        # Arrange
        self.write_claude(dict(deny=["mcp__my_files__write"]), servers=("my files",))

        # Act
        self.get_report()

        # Assert
        self.assertEqual(self.get_servers()["my files"]["disabled_tools"], ["write"])

    def test_a_server_denied_later_is_removed_from_codex(self):
        # Arrange
        self.write_claude()
        self.get_report()
        self.write_claude(dict(deny=["mcp__files"]))

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(self.get_servers(), {})
        self.assertTrue(any("MCP server files" in note and "removed" in note for note in report["notes"]))

    def test_a_tool_denied_later_is_disabled_and_the_user_limits_stay(self):
        # Arrange
        self.write_claude()
        self.get_report()
        limits = 'enabled = false\nenabled_tools = ["read"]\ndisabled_tools = ["old"]\ndefault_tools_approval_mode = "writes"\n'
        self.config.write_text(self.config.read_text().replace(ASK_LINE, limits))
        self.write_claude(dict(deny=["mcp__files__write"]))

        # Act
        report = self.get_report()
        again = self.get_report()

        # Assert
        expected = dict(
            command="files",
            enabled=False,
            enabled_tools=["read"],
            disabled_tools=["old", "write"],
            default_tools_approval_mode="writes",
        )
        self.assertEqual(self.get_servers()["files"], expected)
        self.assertEqual(again["writes"], [])
        self.assertFalse(any("no longer in Codex" in note for note in report["notes"]))

    def test_a_new_limit_leaves_the_other_settings_of_the_server_alone(self):
        # Arrange
        self.write_claude()
        self.get_report()
        own = 'startup_timeout_sec = 20  # slow\n[mcp_servers.files.tools.read]\noutput_token_limit = 5\n'
        self.config.write_text(self.config.read_text() + own)
        self.write_claude(dict(deny=["mcp__files__write"]))

        # Act
        report = self.get_report()

        # Assert
        self.assertTrue(self.config.read_text().endswith(own))
        self.assertEqual(self.get_servers()["files"]["disabled_tools"], ["write"])
        self.assertFalse(any("no longer in Codex" in note for note in report["notes"]))

    def test_a_tool_approved_in_codex_is_named_when_claude_asks(self):
        # Arrange
        self.write_claude()
        self.get_report()
        self.config.write_text(self.config.read_text() + '[mcp_servers.files.tools.read]\napproval_mode = "approve"\n')
        self.write_claude(dict(ask=["mcp__files"]))

        # Act
        report = self.get_report()

        # Assert
        self.assertTrue(any("you approved" in note and "read" in note for note in report["notes"]))

    def test_an_approve_default_of_the_user_gives_way_to_an_ask_rule(self):
        # Arrange
        self.write_claude()
        self.get_report()
        self.config.write_text(self.config.read_text().replace('"prompt"', '"approve"'))
        self.write_claude(dict(ask=["mcp__files"]))

        # Act
        self.get_report()

        # Assert
        self.assertEqual(self.get_servers()["files"]["default_tools_approval_mode"], "prompt")

    def test_a_server_denied_by_the_settings_lists_is_not_migrated(self):
        lists = {
            "denied by name": dict(deniedMcpServers=[dict(serverName="files")]),
            "denied by command": dict(deniedMcpServers=[dict(serverCommand=["files"])]),
            "allowlist without it": dict(allowedMcpServers=[dict(serverName="other")]),
            "empty allowlist": dict(allowedMcpServers=[]),
        }
        for label, settings in lists.items():
            with self.subTest(label):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude(**settings)

                # Act
                report = self.get_report()

                # Assert
                self.assertEqual(self.get_servers(), {})
                self.assertIn("MCP server files", [item for item, _ in report["not_migrated"]])

    def test_a_tool_without_a_rule_asks_in_codex_unless_claude_allows_the_whole_server(self):
        cases = {
            "no rule": ({}, ASK),
            "one tool allowed": (dict(allow=["mcp__files__read"]), ASK),
            "a pattern allowed": (dict(allow=["mcp__files__get_*"]), ASK),
            "the server allowed": (dict(allow=["mcp__files"]), {}),
            "every tool of the server allowed": (dict(allow=["mcp__files__*"]), {}),
            "a pattern Claude ignores": (dict(allow=["mcp__*", "*", "mcp__fil*"]), ASK),
            "allowed, but one tool asks": (dict(allow=["mcp__files"], ask=["mcp__files__x"]), ASK),
        }
        for label, (permissions, expected) in cases.items():
            with self.subTest(label):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude(permissions)

                # Act
                self.get_report()

                # Assert
                self.assertEqual(self.get_servers()["files"], dict(command="files", **expected))

    def test_the_mode_the_user_chose_in_codex_stays_without_an_ask_rule(self):
        for mode in ("auto", "writes", "approve"):
            with self.subTest(mode):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.write_claude()
                self.get_report()
                self.config.write_text(self.config.read_text().replace('"prompt"', f'"{mode}"'))

                # Act
                report = self.get_report()

                # Assert
                self.assertEqual(self.get_servers()["files"]["default_tools_approval_mode"], mode)
                self.assertEqual(report["writes"], [])

    def test_a_server_of_an_earlier_twins_starts_to_ask(self):
        # Arrange
        self.write_claude()
        self.get_report()
        self.config.write_text(self.config.read_text().replace(ASK_LINE, ""))

        # Act
        self.get_report()

        # Assert
        self.assertEqual(self.get_servers()["files"], dict(command="files", **ASK))

    def test_the_same_server_of_the_user_need_not_ask(self):
        # Arrange
        own = '[mcp_servers.files]\ncommand = "files"\n'
        write(self.config, own)
        self.write_claude()

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(report["conflicts"], [])
        self.assertIn(own, self.config.read_text())

    def test_a_policy_that_never_asks_is_named_only_with_servers(self):
        for servers, is_named in (((), False), (("files",), True)):
            with self.subTest(servers):
                # Arrange
                write(self.config, 'approval_policy = "never"\n')
                self.write_claude(servers=servers)

                # Act
                report = self.get_report()

                # Assert
                self.assertEqual(any('"never"' in note for note in report["notes"]), is_named)

    def test_a_server_disabled_for_a_project_is_named(self):
        # Arrange
        self.write_claude(servers=("files", "other"))
        data = json.loads(self.state.read_text())
        data["projects"] = {
            "/work/a": dict(disabledMcpServers=["files"]),
            "/work/b": dict(disabledMcpServers=["files", "unknown"]),
            "/work/c": None,
        }
        self.state.write_text(json.dumps(data))

        # Act
        report = self.get_report()

        # Assert
        notes = [note for note in report["notes"] if "disabled in Claude" in note]
        self.assertEqual(len(notes), 1)
        for part in ("MCP server files", "/work/a", "/work/b"):
            self.assertIn(part, notes[0])


class CodexRestrictionTests(AccessTestCase):
    def test_a_server_with_a_tool_list_is_not_migrated_to_claude(self):
        for limit in ('disabled_tools = ["write"]', 'enabled_tools = ["read"]', "enabled_tools = []"):
            with self.subTest(limit):
                # Arrange
                self.state.unlink(missing_ok=True)
                write(self.config, f'[mcp_servers.files]\ncommand = "f"\n{limit}\n[mcp_servers.free]\ncommand = "g"\n')

                # Act
                report = self.get_report("codex-to-claude")

                # Assert
                self.assertEqual(list(json.loads(self.state.read_text())["mcpServers"]), ["free"])
                self.assertIn("MCP server files", [item for item, _ in report["not_migrated"]])

    def test_an_empty_list_of_disabled_tools_is_no_limit(self):
        # Arrange
        write(self.config, '[mcp_servers.files]\ncommand = "f"\ndisabled_tools = []\n')

        # Act
        self.get_report("codex-to-claude")

        # Assert
        self.assertIn("files", json.loads(self.state.read_text())["mcpServers"])


class SkillInvocationTests(AccessTestCase):
    def write_skill(self, flag=""):
        text = skill("deploy", "Deploy").replace("description:", flag + "description:", 1)
        return write(self.home / ".claude/skills/deploy/SKILL.md", text)

    def test_a_skill_claude_may_not_start_is_explicit_in_codex_too(self):
        adapter = self.home / ".agents/skills/deploy"
        for flag in ("true", "True", '"true"', "yes", "true\nnote: a --- b", "true\r"):
            with self.subTest(flag):
                # Arrange
                self.write_skill(f"note: a --- b\ndisable-model-invocation: {flag}\n")

                # Act
                self.get_report()
                again = self.get_report()

                # Assert
                self.assertTrue((adapter / "agents/openai.yaml").read_text().endswith(READ_ONLY_POLICY))
                self.assertTrue((adapter / "SKILL.md").is_file())
                self.assertEqual(again["writes"], [])

    def test_an_ordinary_skill_gets_no_policy_file(self):
        for flag in ("", "disable-model-invocation: false\n"):
            with self.subTest(flag):
                # Arrange
                self.write_skill(flag)

                # Act
                self.get_report()

                # Assert
                self.assertFalse((self.home / ".agents/skills/deploy/agents").exists())

    def test_a_flag_removed_in_claude_is_removed_in_codex(self):
        # Arrange
        self.write_skill("disable-model-invocation: true\n")
        self.get_report()
        self.write_skill()

        # Act
        self.get_report()

        # Assert
        policy = (self.home / ".agents/skills/deploy/agents/openai.yaml").read_text()
        self.assertIn("allow_implicit_invocation: true", policy)

    def test_a_skill_is_not_migrated_when_its_limit_cannot_be_written(self):
        # Arrange
        own = write(self.home / ".agents/skills/deploy/agents/openai.yaml", "interface: {}\n")
        self.write_skill("disable-model-invocation: true\n")

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(own.read_text(), "interface: {}\n")
        self.assertFalse((self.home / ".agents/skills/deploy/SKILL.md").exists())
        self.assertIn(str(own), [path for path, _ in report["conflicts"]])

    def test_a_codex_skill_without_implicit_use_is_marked_for_claude(self):
        cases = {
            READ_ONLY_POLICY: True,
            "policy: {allow_implicit_invocation: False}\n": True,
            'policy:\n  "allow_implicit_invocation": FALSE\n': True,
            "policy:\n  allow_implicit_invocation: true\n": False,
            "# allow_implicit_invocation: false\n": False,
        }
        for policy, marked in cases.items():
            with self.subTest(policy):
                # Arrange
                write(self.home / ".agents/skills/lint/SKILL.md", skill("lint", "Lint"))
                write(self.home / ".agents/skills/lint/agents/openai.yaml", policy)

                # Act
                self.get_report("codex-to-claude")

                # Assert
                adapter = (self.home / ".claude/skills/lint/SKILL.md").read_text()
                self.assertEqual("disable-model-invocation: true\n" in adapter.split("---")[1], marked)

    def test_an_unreadable_command_is_skipped_and_the_rest_is_migrated(self):
        # Arrange
        self.write_skill()
        commands = self.home / ".claude/commands"
        commands.mkdir(parents=True)
        (commands / "gone.md").symlink_to(commands / "nowhere.md")
        (commands / "latin.md").write_bytes(b"caf\xe9\n")

        # Act
        report = self.get_report()

        # Assert
        skipped = [item for item, _ in report["not_migrated"]]
        for name in ("gone.md", "latin.md"):
            self.assertIn(str(commands / name), skipped)
        self.assertTrue((self.home / ".agents/skills/deploy/SKILL.md").is_file())

    def test_only_a_policy_file_of_twins_is_hidden_from_git(self):
        # Arrange
        project = git_init(self.home / "project")
        for name, flag in (("own", ""), ("limited", "disable-model-invocation: true\n")):
            text = skill(name, name).replace("description:", flag + "description:", 1)
            write(project / f".claude/skills/{name}/SKILL.md", text)
        write(project / ".agents/skills/own/agents/openai.yaml", "interface: {}\n")

        # Act
        self.twins(
            "migrate",
            "claude-to-codex",
            "--apply",
            "--project",
            str(project),
        )

        # Assert
        hidden = (project / ".git/info/exclude").read_text()
        self.assertIn("/.agents/skills/limited/agents/openai.yaml", hidden)
        self.assertNotIn("/.agents/skills/own/agents/openai.yaml", hidden)

    def test_the_fields_the_user_added_to_a_policy_file_stay(self):
        # Arrange
        self.write_skill("disable-model-invocation: true\n")
        self.get_report()
        policy = self.home / ".agents/skills/deploy/agents/openai.yaml"
        edited = policy.read_text() + "interface:\n  display_name: Deploy\n"
        policy.write_text(edited)

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(policy.read_text(), edited)
        self.assertEqual(report["conflicts"], [])

    def test_a_skill_is_never_written_before_its_limit(self):
        # Arrange
        self.write_skill("disable-model-invocation: true\n")
        replace = os.replace

        def fail_on_policy(source, target):
            if str(target).endswith("openai.yaml"):
                raise OSError("disk trouble")
            replace(source, target)

        # Act
        with mock.patch("twins.backup.os.replace", fail_on_policy):
            code, _ = self.twins(
                "migrate",
                "claude-to-codex",
                "--apply",
            )

        # Assert
        self.assertEqual(code, 1)
        self.assertFalse((self.home / ".agents/skills/deploy/SKILL.md").exists())

    def test_a_command_with_the_name_of_a_skill_does_not_lift_its_limit(self):
        adapter = self.home / ".agents/skills/deploy"
        for runs in (1, 2):
            with self.subTest(runs):
                # Arrange
                self.write_skill("disable-model-invocation: true\n")
                write(self.home / ".claude/commands/deploy.md", "Deploy.\n")

                # Act
                report = self.get_report()

                # Assert
                self.assertIn(READ_ONLY_POLICY, (adapter / "agents/openai.yaml").read_text())
                self.assertIn("skills/deploy/SKILL.md", (adapter / "SKILL.md").read_text())
                self.assertIn(str(adapter / "SKILL.md"), [path for path, _ in report["conflicts"]])

    def test_a_byte_order_mark_does_not_hide_the_limit(self):
        # Arrange
        text = "\ufeff---\ndisable-model-invocation: true\n---\nRelease.\n"
        write(self.home / ".claude/commands/release.md", text)

        # Act
        self.get_report()

        # Assert
        policy = self.home / ".agents/skills/release/agents/openai.yaml"
        self.assertIn(READ_ONLY_POLICY, policy.read_text())

    def test_the_own_skill_of_the_user_keeps_its_policy_and_is_not_called_an_adapter(self):
        adapter = self.home / ".agents/skills/deploy"
        cases = {
            "policy written by Twins": (True, ""),
            "policy of the user": (False, "disable-model-invocation: true\n"),
        }
        for label, (is_of_twins, flag) in cases.items():
            with self.subTest(label):
                # Arrange
                self.write_skill("disable-model-invocation: true\n")
                self.get_report()
                write(adapter / "SKILL.md", skill("deploy", "Mine"))
                if not is_of_twins:
                    write(adapter / "agents/openai.yaml", "interface: {}\n")
                before = (adapter / "agents/openai.yaml").read_text()
                self.write_skill(flag)

                # Act
                report = self.get_report()

                # Assert
                self.assertEqual((adapter / "agents/openai.yaml").read_text(), before)
                self.assertFalse(any("by hand" in reason for _, reason in report["conflicts"]))

    def test_managed_settings_are_named(self):
        managed = write(self.home / "managed-settings.json", "{}")
        for path, is_named in ((managed, True), (self.home / "none.json", False)):
            with self.subTest(is_named):
                # Arrange
                self.write_claude()

                # Act
                with mock.patch("twins.codex_servers.MANAGED_SETTINGS", (path,)):
                    report = self.get_report()

                # Assert
                self.assertEqual(any("managed settings" in note for note in report["notes"]), is_named)

    def test_the_order_of_disabled_tools_does_not_matter(self):
        # Arrange
        self.write_claude(dict(deny=["mcp__files__a", "mcp__files__b"]))
        self.get_report()
        self.config.write_text(self.config.read_text().replace('["a", "b"]', '["b", "a"]'))

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(report["writes"], [])
        self.assertFalse(any("stay in Codex" in note for note in report["notes"]))
