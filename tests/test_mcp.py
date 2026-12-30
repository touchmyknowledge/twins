import tomllib
import unittest

import helpers  # noqa: F401

from twins import mcp


class McpTests(unittest.TestCase):
    def test_a_table_reads_back_as_the_same_entry_for_awkward_values(self):
        # Arrange
        entry = {"command": "C:\\tools\\srv \"x\"", "args": ["--name=ünï", "tab\there"],
                 "env": {"WEIRD KEY": "line1\nline2"}}

        # Act
        text = mcp.toml_table("odd name.v2", entry)

        # Assert
        self.assertEqual(tomllib.loads(text)["mcp_servers"]["odd name.v2"], entry)
        self.assertEqual(mcp.managed_names(text), ["odd name.v2"])

    def test_every_ascii_control_character_in_a_value_reads_back(self):
        for code in [*range(32), 127]:
            with self.subTest(code):
                # Arrange
                entry = dict(command="a", env=dict(KEY=f"x{chr(code)}y"))

                # Act
                text = mcp.toml_table("a", entry)

                # Assert
                self.assertEqual(tomllib.loads(text)["mcp_servers"]["a"], entry)

    def test_an_error_about_an_env_name_that_utf8_cannot_hold_is_still_printable(self):
        # Arrange
        entry = dict(command="a", env={"\ud800": None})

        # Act
        with self.assertRaises(ValueError) as raised:
            mcp.toml_table("a", entry)

        # Assert
        self.assertIn(b"\\ud800", str(raised.exception).encode())

    def test_removing_a_managed_table_keeps_its_neighbours(self):
        # Arrange
        head = 'model = "m"\n\n[mcp_servers.native]\ncommand = "n"\n\n'
        managed = mcp.toml_table("files", {"command": "f", "env": {"A": "1"}})
        tail = "\n[mcp_servers.filesystem]\ncommand = \"keep\"\n"

        # Act
        text = mcp.without_managed(head + managed + tail, "files")

        # Assert
        parsed = tomllib.loads(text)
        self.assertEqual(sorted(parsed["mcp_servers"]), ["filesystem", "native"])
        self.assertEqual(parsed["model"], "m")

    def test_removing_a_managed_table_keeps_whatever_the_user_wrote_after_it(self):
        # Arrange
        managed = mcp.toml_table("files", dict(command="f", env=dict(A="1")))
        own = {
            "indented table": '  [mcp_servers.mine]\n  command = "m"\n',
            "table indented by a tab": '\t[mcp_servers.mine]\n\tcommand = "m"\n',
            "spaces inside the brackets": '[ mcp_servers.mine ]\ncommand = "m"\n',
            "array of tables": '  [[rules]]\n  name = "r"\n',
            "comment before a table": '# my note\n[mcp_servers.mine]\ncommand = "m"\n',
            "comment at the end": "  # my note\n",
        }
        for label, text in own.items():
            with self.subTest(label):
                # Act
                left = mcp.without_managed(managed + text, "files")

                # Assert
                self.assertEqual(left, text)

    def test_an_indented_subtable_of_the_managed_server_goes_with_it(self):
        # Arrange
        managed = mcp.toml_table("files", dict(command="f"))
        subtable = '  [mcp_servers.files.env]\n  A = "1"\n'

        # Act
        left = mcp.without_managed(managed + subtable, "files")

        # Assert
        self.assertEqual(left, "")

    def test_claude_entries_convert_by_transport(self):
        cases = [
            ({"type": "stdio", "command": "a", "args": ["b"], "env": {"K": "v"}},
             ({"command": "a", "args": ["b"], "env": {"K": "v"}}, [])),
            ({"command": "a"}, ({"command": "a"}, [])),
            ({"type": "http", "url": "https://x.invalid", "headers": {"H": "v"}},
             ({"url": "https://x.invalid"}, ["headers"])),
            ({"type": "ws"}, (None, ["type ws without a usable command or url"])),
        ]
        for server, expected in cases:
            with self.subTest(server=server):
                # Act
                result = mcp.claude_to_codex(server)

                # Assert
                self.assertEqual(result, expected)

    def test_codex_entries_convert_and_report_what_has_no_claude_key(self):
        # Arrange
        server = {"command": "a", "args": ["b"], "enabled": True, "startup_timeout_sec": 5,
                  "tools": {"t": {"approval_mode": "approve"}}}

        # Act
        entry, unknown = mcp.codex_to_claude(server)

        # Assert
        self.assertEqual(entry, {"type": "stdio", "command": "a", "args": ["b"]})
        self.assertEqual(unknown, ["startup_timeout_sec"])
        self.assertEqual(mcp.approval_modes(server), {"t": "approve"})

    def test_a_server_disabled_in_codex_is_not_converted(self):
        # Arrange
        server = {"command": "a", "enabled": False}

        # Act
        entry, reasons = mcp.codex_to_claude(server)

        # Assert
        self.assertIsNone(entry)
        self.assertEqual(reasons, ["disabled in Codex, not migrated"])

    def test_an_empty_env_is_dropped_in_both_directions(self):
        # Arrange
        claude_server = {"type": "stdio", "command": "a", "env": {}}
        codex_server = {"command": "a", "env": {}}

        # Act
        to_codex, _ = mcp.claude_to_codex(claude_server)
        to_claude, _ = mcp.codex_to_claude(codex_server)

        # Assert
        self.assertEqual(to_codex, {"command": "a"})
        self.assertEqual(tomllib.loads(mcp.toml_table("a", to_codex))["mcp_servers"]["a"], to_codex)
        self.assertEqual(to_claude, {"type": "stdio", "command": "a"})
