import json
import tomllib

from helpers import ASK, HomeTestCase, write

SECRET = "made-up-secret"


class EnvTestCase(HomeTestCase):
    copy_env = False

    def setUp(self):
        super().setUp()
        self.config = self.home / ".codex/config.toml"
        self.state = self.home / ".claude.json"

    def get_report(self, direction="claude-to-codex", *options):
        code, report = self.twins(
            "migrate",
            direction,
            "--apply",
            *options,
        )
        self.assertNotEqual(code, 2, self.last_stderr)
        self.assertNotIn(SECRET, json.dumps(report) + self.last_stderr)
        return report

    def write_server(self, **server):
        write(self.state, json.dumps(dict(mcpServers=dict(db=server))))

    def get_codex_server(self):
        return tomllib.loads(self.config.read_text()).get("mcp_servers", {}).get("db")

    def get_claude_server(self):
        return json.loads(self.state.read_text())["mcpServers"].get("db") if self.state.is_file() else None

    def find_reason(self, report):
        return " ".join(reason for item, reason in report["not_migrated"] if item == "MCP server db")


class ClaudeToCodexEnvTests(EnvTestCase):
    def test_a_reference_goes_by_name_without_a_value(self):
        # Arrange
        self.write_server(command="d", env=dict(TOKEN="${TOKEN}", OTHER="${OTHER}"))

        # Act
        self.get_report()
        again = self.get_report()

        # Assert
        self.assertEqual(self.get_codex_server(), dict(command="d", env_vars=["TOKEN", "OTHER"], **ASK))
        self.assertEqual(again["writes"], [])

    def test_a_literal_value_needs_the_flag(self):
        # Arrange
        self.write_server(command="d", env=dict(TOKEN=SECRET, REF="${REF}"))

        # Act
        refused = self.get_report()
        absent = self.get_codex_server()
        self.get_report("claude-to-codex", "--copy-env")

        # Assert
        self.assertIsNone(absent)
        for part in ("TOKEN", "--copy-env"):
            self.assertIn(part, self.find_reason(refused))
        self.assertNotIn("REF", self.find_reason(refused))
        self.assertEqual(self.get_codex_server(), dict(command="d", env_vars=["REF"], env=dict(TOKEN=SECRET), **ASK))

    def test_a_server_copied_before_stays_without_the_flag(self):
        # Arrange
        self.write_server(command="d", env=dict(TOKEN=SECRET))
        self.get_report("claude-to-codex", "--copy-env")
        before = self.config.read_text()

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(self.config.read_text(), before)
        self.assertEqual(self.find_reason(report), "")

    def test_a_changed_value_is_not_copied_without_the_flag(self):
        # Arrange
        self.write_server(command="d", env=dict(TOKEN="old"))
        self.get_report("claude-to-codex", "--copy-env")
        self.write_server(command="d", env=dict(TOKEN=SECRET))

        # Act
        report = self.get_report()

        # Assert
        self.assertEqual(self.get_codex_server()["env"], dict(TOKEN="old"))
        self.assertIn("--copy-env", self.find_reason(report))
        self.assertTrue(any("earlier run is kept" in note for note in report["notes"]))

    def test_a_placeholder_codex_cannot_fill_stops_the_server(self):
        servers = {
            "another name": dict(command="d", env=dict(A="${B}")),
            "a default": dict(command="d", env=dict(A="${A:-x}")),
            "part of a value": dict(command="d", env=dict(A="x${A}")),
            "an argument": dict(command="d", args=["--key", "${A}"]),
            "the command": dict(command="${HOME}/d"),
            "the address": dict(type="http", url="https://x.invalid/${A}"),
        }
        for label, server in servers.items():
            with self.subTest(label):
                # Arrange
                self.write_server(**server)

                # Act
                report = self.get_report("claude-to-codex", "--copy-env")

                # Assert
                self.assertIsNone(self.get_codex_server())
                self.assertIn("does not fill", self.find_reason(report))


class CodexToClaudeEnvTests(EnvTestCase):
    def test_a_variable_passed_by_name_becomes_a_reference(self):
        # Arrange
        write(self.config, '[mcp_servers.db]\ncommand = "d"\nenv_vars = ["TOKEN"]\n')

        # Act
        self.get_report("codex-to-claude")

        # Assert
        self.assertEqual(self.get_claude_server(), dict(type="stdio", command="d", env=dict(TOKEN="${TOKEN}")))

    def test_a_literal_value_needs_the_flag(self):
        # Arrange
        write(self.config, f'[mcp_servers.db]\ncommand = "d"\nenv_vars = ["REF"]\nenv = {{ TOKEN = "{SECRET}" }}\n')

        # Act
        refused = self.get_report("codex-to-claude")
        absent = self.get_claude_server()
        self.get_report("codex-to-claude", "--copy-env")

        # Assert
        self.assertIsNone(absent)
        for part in ("TOKEN", "--copy-env"):
            self.assertIn(part, self.find_reason(refused))
        self.assertEqual(self.get_claude_server()["env"], dict(TOKEN=SECRET, REF="${REF}"))

    def test_a_value_codex_takes_literally_does_not_become_a_reference(self):
        # Arrange
        write(self.config, '[mcp_servers.db]\ncommand = "d"\nenv = { A = "${A}" }\n')

        # Act
        report = self.get_report("codex-to-claude", "--copy-env")

        # Assert
        self.assertIsNone(self.get_claude_server())
        self.assertIn("Claude would fill", self.find_reason(report))

    def test_a_variable_from_another_machine_is_reported(self):
        # Arrange
        write(self.config, '[mcp_servers.db]\ncommand = "d"\nenv_vars = [{ name = "A", source = "remote" }]\n')

        # Act
        report = self.get_report("codex-to-claude")

        # Assert
        self.assertIsNone(self.get_claude_server())
        self.assertIn("env_vars", self.find_reason(report))

    def test_a_placeholder_in_an_address_or_a_wrong_type_stops_the_server(self):
        for line in ('url = "https://x.invalid/?k=${A}"', 'command = "d"\nenv_vars = "TOKEN"', 'command = "d"\nenv = "x"'):
            with self.subTest(line):
                # Arrange
                write(self.config, f"[mcp_servers.db]\n{line}\n")

                # Act
                report = self.get_report("codex-to-claude", "--copy-env")

                # Assert
                self.assertIsNone(self.get_claude_server())
                self.assertNotEqual(self.find_reason(report), "")
