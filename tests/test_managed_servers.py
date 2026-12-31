import json
import os
import tomllib
from unittest import mock

from helpers import HomeTestCase, write

from twins import mcp

TAG = f'{mcp.TAG}"files"\n'


class ManagedServerTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.config = self.home / ".codex/config.toml"
        self.state = self.home / ".claude.json"
        allowed = dict(permissions=dict(allow=["mcp__files", "mcp__first", "mcp__second", "mcp__mine"]))
        write(self.home / ".claude/settings.json", json.dumps(allowed))

    def get_report(self, direction="claude-to-codex"):
        code, report = self.twins(
            "migrate",
            direction,
            "--apply",
        )
        self.assertEqual(code, 0, self.last_stderr)
        return report

    def get_report_for(self, **servers):
        write(self.state, json.dumps(dict(mcpServers=servers)))
        return self.get_report()

    def get_servers(self):
        return tomllib.loads(self.config.read_text()).get("mcp_servers", {})

    def test_an_unchanged_server_leaves_the_edits_of_the_user_alone(self):
        # Arrange
        server = dict(command="f", env=dict(A="1"))
        self.get_report_for(files=server)
        edited = self.config.read_text().replace(
            'command = "f"\n',
            'command = "f"  # why this one\nstartup_timeout_sec = 20\n',
        )
        self.config.write_text(edited)

        # Act
        report = self.get_report_for(files=server)

        # Assert
        self.assertEqual(report["writes"], [])
        self.assertEqual(self.config.read_text(), edited)

    def test_a_changed_server_keeps_every_table_and_comment_that_is_not_its_own(self):
        own = {
            "tool approval": '[mcp_servers.files.tools.read]\napproval_mode = "approve"\n',
            "indented table": '  [mcp_servers.mine]\n  command = "m"\n',
            "table with spaces and quotes": '\t[ mcp_servers . "mine" ]\ncommand = "m"\n',
            "array of tables": '  [[rules]]\n  name = "r"\n',
            "comment before a table": '# my note\n[mcp_servers.mine]\ncommand = "m"\n',
            "comment at the end": "  # my note\n",
            "multi-line text": '[notes]\ntext = """\n[mcp_servers.files]\n# twins-managed mcp_servers "files"\n"""\n',
        }
        for label, text in own.items():
            with self.subTest(label):
                # Arrange
                self.config.unlink(missing_ok=True)
                self.get_report_for(files=dict(command="f", env=dict(A="1")))
                self.config.write_text(self.config.read_text() + text)

                # Act
                self.get_report_for(files=dict(command="g"))
                again = self.get_report_for(files=dict(command="g"))

                # Assert
                written = self.config.read_text()
                self.assertTrue(written.endswith(text), written)
                self.assertEqual(self.get_servers()["files"]["command"], "g")
                self.assertNotIn("env", self.get_servers()["files"])
                self.assertEqual(again["writes"], [])

    def test_other_spellings_of_the_own_table_are_replaced_and_removed(self):
        spellings = {
            "indented": '  [mcp_servers.files]\n  command = "f"\n  [mcp_servers.files.env]\n  A = "1"\n',
            "spaced": '[ mcp_servers.files ]\ncommand = "f"\n[ mcp_servers . files . env ]\nA = "1"\n',
            "quoted": '[mcp_servers."files"]\ncommand = "f"\n[mcp_servers."files".env]\nA = "1"\n',
            "multi-line value": '[mcp_servers.files]\ncommand = "f"\nargs = [\n  "a",\n]\n'
                                '[mcp_servers.files.env]\nA = """\n  [client]\n# x\n"""\n',
            "approval in the middle": '[mcp_servers.files]\ncommand = "f"\n[mcp_servers.files.tools.read]\n'
                                      'approval_mode = "approve"\n[mcp_servers.files.env]\nA = "1"\n',
        }
        for label, table in spellings.items():
            with self.subTest(label):
                # Arrange
                write(self.config, TAG + table)

                # Act
                self.get_report_for(files=dict(command="g"))
                replaced = self.get_servers()["files"]
                self.get_report_for()

                # Assert
                replaced.pop("tools", None)
                self.assertEqual(replaced, dict(command="g"))
                self.assertEqual(self.get_servers(), {})
                self.assertNotIn(mcp.TAG, self.config.read_text())
                self.assertNotIn("client", self.config.read_text())

    def test_a_line_separator_in_a_value_leaves_nothing_behind(self):
        # Arrange
        server = dict(command="f", env=dict(A="x\u2028#note"))
        self.get_report_for(files=server)

        # Act
        again = self.get_report_for(files=server)
        self.get_report_for()

        # Assert
        self.assertEqual(again["writes"], [])
        self.assertNotIn("note", self.config.read_text())

    def test_changing_one_server_keeps_the_order(self):
        # Arrange
        self.get_report_for(first=dict(command="a"), second=dict(command="b"))

        # Act
        self.get_report_for(first=dict(command="changed"), second=dict(command="b"))

        # Assert
        self.assertEqual(" ".join(self.get_servers()), "first second")

    def test_a_missing_state_file_keeps_the_servers_and_says_so(self):
        # Arrange
        self.get_report_for(files=dict(command="f"))
        before = self.config.read_text()
        self.state.unlink()

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(self.config.read_text(), before)
        self.assertTrue(any(".claude.json" in note and "kept" in note for note in report["notes"]))

    def test_a_state_file_that_vanishes_during_the_run_removes_no_server(self):
        # Arrange
        self.get_report_for(files=dict(command="f"))
        before = self.config.read_text()
        is_file = type(self.state).is_file
        answers = iter([True])

        def is_there_once(path, **options):
            return next(answers, False) if path == self.state else is_file(path, **options)

        # Act
        with mock.patch.object(type(self.state), "is_file", is_there_once):
            self.get_report()

        # Assert
        self.assertEqual(self.config.read_text(), before)

    def test_a_missing_state_file_gets_no_note_when_nothing_was_migrated(self):
        # Arrange
        write(self.config, 'model = "m"\n')

        # Act
        report = self.get_report()

        # Assert
        self.assertFalse(any(".claude.json" in note for note in report["notes"]))

    def test_a_tag_without_its_table_is_removed_and_a_later_table_of_the_user_stays(self):
        # Arrange
        write(self.config, f'model = "m"\n\n{TAG}')

        # Act
        first = self.get_report()
        cleaned = self.config.read_text()
        self.config.write_text(cleaned + '[mcp_servers.files]\ncommand = "own"\n')
        self.get_report_for()

        # Assert
        self.assertFalse(any("files" in note or ".claude.json" in note for note in first["notes"]))
        self.assertNotIn(mcp.TAG, cleaned)
        self.assertEqual(self.get_servers()["files"], dict(command="own"))

    def test_the_other_direction_does_not_create_a_state_file_without_the_migrated_servers(self):
        # Arrange
        self.get_report_for(files=dict(command="f"), docs=dict(command="d"))
        self.config.write_text(self.config.read_text() + '[mcp_servers.own]\ncommand = "o"\n')
        before = self.config.read_text()
        self.state.unlink()

        # Act
        report = self.get_report("codex-to-claude")
        self.get_report()

        # Assert
        self.assertFalse(self.state.exists())
        self.assertIn("MCP servers", [item for item, _ in report["not_migrated"]])
        self.assertEqual(self.config.read_text(), before)

    def test_a_state_file_that_is_not_an_object_stops_both_directions(self):
        # Arrange
        self.get_report_for(files=dict(command="f"))
        before = self.config.read_text()
        for content in ("null", "[]", "false"):
            for direction in ("claude-to-codex", "codex-to-claude"):
                with self.subTest(f"{content} {direction}"):
                    self.state.write_text(content)

                    # Act
                    code, _ = self.twins(
                        "migrate",
                        direction,
                        "--apply",
                    )

                    # Assert
                    self.assertEqual(code, 2)
                    self.assertIn("is not a JSON object", self.last_stderr)
                    self.assertEqual(self.state.read_text(), content)
                    self.assertEqual(self.config.read_text(), before)

    def test_a_changed_server_keeps_approvals_and_loses_settings_of_the_old_connection(self):
        # Arrange
        self.get_report_for(files=dict(type="http", url="https://a.invalid"))
        self.config.write_text(
            self.config.read_text()
            + 'startup_timeout_sec = 20\ntools.read.approval_mode = "prompt"\n'
            + '[mcp_servers.files.http_headers]\nAuthorization = "made-up-secret"\n'
            + '[mcp_servers.files.tools.write]\napproval_mode = "approve"\n'
        )
        changed = {
            "another address": dict(type="http", url="https://b.invalid"),
            "a command": dict(command="f", env=dict(A="1")),
        }
        start = self.config.read_text()
        for label, server in changed.items():
            with self.subTest(label):
                self.config.write_text(start)

                # Act
                report = self.get_report_for(files=server)

                # Assert
                written = self.get_servers()["files"]
                approvals = dict(read=dict(approval_mode="prompt"), write=dict(approval_mode="approve"))
                self.assertEqual(written.pop("tools"), approvals)
                server.pop("type", None)
                self.assertEqual(written, server)
                self.assertTrue(any("http_headers, startup_timeout_sec" in note for note in report["notes"]))
                self.assertNotIn("made-up-secret", json.dumps(report))

    def test_a_comment_in_the_main_table_does_not_move_under_env(self):
        # Arrange
        self.get_report_for(files=dict(command="f", env=dict(A="1")))
        self.config.write_text(self.config.read_text().replace('command = "f"\n', 'command = "f"\n# enabled = false\n'))

        # Act
        self.get_report_for(files=dict(command="g", env=dict(A="1")))
        self.config.write_text(self.config.read_text().replace("# enabled", "enabled"))

        # Assert
        self.assertEqual(self.get_servers()["files"], dict(command="g", enabled=False, env=dict(A="1")))

    def test_a_new_env_table_does_not_take_the_comment_of_the_next_table(self):
        # Arrange
        self.get_report_for(files=dict(command="f"))
        note = '\n# my note\n[mcp_servers.mine]\ncommand = "m"\n'
        self.config.write_text(self.config.read_text() + note)

        # Act
        self.get_report_for(files=dict(command="f", env=dict(A="1")))

        # Assert
        self.assertTrue(self.config.read_text().endswith(note))
        self.assertEqual(self.get_servers()["files"]["env"], dict(A="1"))

    def test_a_tag_works_when_the_env_table_stands_first(self):
        # Arrange
        write(self.config, TAG + '[mcp_servers.files.env]\nA = "1"\n[mcp_servers.files]\ncommand = "f"\n')

        # Act
        self.get_report_for(files=dict(command="g", env=dict(B="2")))
        changed = self.get_servers()["files"]
        report = self.get_report_for()

        # Assert
        self.assertEqual(changed, dict(command="g", env=dict(B="2")))
        self.assertEqual(self.get_servers(), {})
        self.assertTrue(any("MCP server files: removed" in note for note in report["notes"]))

    def test_a_server_apart_from_its_tag_is_left_to_the_user_and_named(self):
        own = {
            "behind another table": '[mcp_servers.mine]\ncommand = "m"\n[mcp_servers.files]\ncommand = "own"\n',
            "inline": '[mcp_servers]\nfiles = { command = "own" }\n',
            "dotted": 'mcp_servers.files.command = "own"\n',
        }
        for label, text in own.items():
            for servers in (dict(), dict(files=dict(command="g"))):
                with self.subTest(f"{label} {list(servers)}"):
                    # Arrange
                    write(self.config, TAG + text)

                    # Act
                    report = self.get_report_for(**servers)

                    # Assert
                    self.assertEqual(self.get_servers()["files"], dict(command="own"))
                    self.assertTrue(any("files" in note and "yours" in note for note in report["notes"]))

    def test_a_file_without_a_final_newline_gets_a_valid_env_table(self):
        for ending in ("", " # keep"):
            with self.subTest(ending):
                # Arrange
                last = f'tools.read.approval_mode = "prompt"{ending}'
                write(self.config, f'{TAG}[mcp_servers.files]\ncommand = "f"\n{last}')

                # Act
                self.get_report_for(files=dict(command="f", env=dict(A="1")))
                again = self.get_report_for(files=dict(command="f", env=dict(A="1")))

                # Assert
                self.assertEqual(self.get_servers()["files"]["env"], dict(A="1"))
                self.assertIn(last + "\n", self.config.read_text())
                self.assertEqual(again["writes"], [])

    def test_a_removed_env_variable_is_named_without_its_value(self):
        # Arrange
        server = dict(command="f", env=dict(A="1"))
        self.get_report_for(files=server)
        self.config.write_text(self.config.read_text() + 'MINE = "made-up-secret"\n')

        # Act
        report = self.get_report_for(files=server)

        # Assert
        self.assertTrue(any("env.MINE" in note for note in report["notes"]))
        self.assertNotIn("made-up-secret", json.dumps(report))

    def test_a_linked_config_is_a_conflict_without_a_note_about_removal(self):
        # Arrange
        self.get_report_for(files=dict(command="f"))
        real = self.home / "dotfiles.toml"
        self.config.rename(real)
        self.config.symlink_to(real)
        self.state.write_text("{}")

        # Act
        _, report = self.twins(
            "migrate",
            "claude-to-codex",
            "--apply",
        )

        # Assert
        self.assertIn(str(self.config), [path for path, _ in report["conflicts"]])
        self.assertFalse(any("MCP server files" in note for note in report["notes"]))
        self.assertIn("files", self.get_servers())

    def test_a_comment_that_only_looks_like_a_tag_stays(self):
        for text in ("are listed below", "7"):
            with self.subTest(text):
                # Arrange
                comment = f"{mcp.TAG}{text}\n"
                write(self.config, comment)

                # Act
                self.get_report_for(files=dict(command="f"))

                # Assert
                self.assertIn(comment, self.config.read_text())

    def test_a_long_value_is_not_parsed_again_at_every_line(self):
        # Arrange
        lines = "- [ ] a line of the [instructions](https://x.invalid) {x}\n" * 1000
        loads = tomllib.loads

        # Act
        with mock.patch("twins.mcp.tomllib.loads", side_effect=loads) as counted:
            statements = mcp.find_statements(f'text = """\n{lines}"""\nmodel = "m"\n')

        # Assert
        self.assertEqual(len(statements), 2)
        self.assertLess(counted.call_count, 5)

    def test_removing_a_server_keeps_the_comments_beside_it(self):
        # Arrange
        self.get_report_for(files=dict(command="f"))
        self.config.write_text(self.config.read_text() + '# my note\n[mcp_servers.mine]\ncommand = "m"\n')

        # Act
        self.get_report_for()

        # Assert
        self.assertTrue(self.config.read_text().endswith('# my note\n[mcp_servers.mine]\ncommand = "m"\n'))
        self.assertEqual(self.get_servers(), dict(mine=dict(command="m")))

    def test_a_tag_without_its_table_does_not_hide_a_server_of_the_user_from_claude(self):
        # Arrange
        write(self.config, f'[mcp_servers.files]\ncommand = "own"\n\n{TAG}')
        write(self.state, "{}")

        # Act
        self.get_report("codex-to-claude")

        # Assert
        self.assertEqual(json.loads(self.state.read_text())["mcpServers"]["files"]["command"], "own")

    def test_approvals_left_without_their_server_are_a_conflict_not_a_managed_server(self):
        # Arrange
        write(self.config, TAG + '[mcp_servers.files.tools.read]\napproval_mode = "approve"\n')

        # Act
        report = self.get_report_for(files=dict(command="f"))

        # Assert
        self.assertIn("MCP server files", [item for item, _ in report["conflicts"]])
        self.assertEqual(self.get_servers()["files"], dict(tools=dict(read=dict(approval_mode="approve"))))

    def test_variables_are_named_only_when_codex_no_longer_gets_them(self):
        # Arrange
        self.get_report_for(files=dict(command="f", env=dict(A="1")))
        self.config.write_text(self.config.read_text().replace('command = "f"\n', 'command = "f"\nenv_vars = ["MINE"]\n'))

        # Act
        report = self.get_report_for(files=dict(command="f", env=dict(A="${A}")))

        # Assert
        notes = " ".join(note for note in report["notes"] if "no longer in Codex" in note)
        self.assertIn("env.MINE", notes)
        self.assertNotIn("env.A", notes)
