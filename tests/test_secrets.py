import json

from helpers import HomeTestCase, write

from twins import claude_to_codex

SECRET = "made-up-secret"


class SecretTests(HomeTestCase):
    def test_no_permission_rule_shows_the_text_of_a_command(self):
        # Arrange
        rules = [
            f"Bash(curl -H 'Authorization: Bearer {SECRET}' https://x.invalid)",
            f"Bash(TOKEN={SECRET} deploy:*)",
            f"PowerShell(login {SECRET})",
            f"SomeNewTool({SECRET})",
            f"Bash({SECRET}",
        ]
        permissions = dict(
            allow=rules,
            deny=rules,
            defaultMode=dict(token=SECRET),
        )
        write(self.home / ".claude/settings.json", json.dumps(dict(permissions=permissions)))
        for options in ([], ["--apply"]):
            with self.subTest(options):
                # Act
                code, report = self.twins(
                    "migrate",
                    "claude-to-codex",
                    *options,
                )

                # Assert
                self.assertEqual(code, 0, self.last_stderr)
                self.assertNotIn(SECRET, json.dumps(report) + self.last_stderr)
                self.assertEqual(sum("permissions." in item for item, _ in report["not_migrated"]), 11)

    def test_a_rule_keeps_what_the_user_needs_to_recognise_it(self):
        cases = {
            "Bash(npm install:*)": "Bash(npm …)",
            "Bash": "Bash",
            "Bash(A=1 deploy)": "Bash(…)",
            "Read(./.env)": "Read(./.env)",
            "WebFetch(domain:x.invalid)": "WebFetch(domain:x.invalid)",
            "mcp__files__delete": "mcp__files__delete",
        }
        for rule, shown in cases.items():
            with self.subTest(rule):
                self.assertEqual(claude_to_codex.get_rule_shown(rule), shown)

    def test_a_failed_codex_hook_is_named_without_its_command(self):
        # Arrange
        script = write(self.home / "guard.sh", "exit 3\n")
        bridge = self.home / ".claude/twins/reverse_bridge.py"
        write(self.home / ".codex/config.toml", "")
        outcomes = {
            f"API_KEY={SECRET} false": ("inline hook", "code 1"),
            f"API_KEY={SECRET} bash {script}": ("guard.sh", "code 3"),
            f"API_KEY={SECRET} bash -c 'exit 2'": ("inline hook", "refused"),
            f"export API_KEY={SECRET}; echo '{{\"decision\":\"block\"}}'": ("inline hook", "refused"),
            f"export API_KEY={SECRET}; sleep 30": ("inline hook", "TimeoutExpired"),
        }
        self.twins(
            "migrate",
            "codex-to-claude",
            "--apply",
        )
        event = dict(
            session_id="s",
            cwd=str(self.home),
            tool_name="Bash",
            tool_input=dict(command="ls"),
        )
        for command, expected in outcomes.items():
            with self.subTest(command.replace(SECRET, "")):
                handler = dict(
                    type="command",
                    command=command,
                    timeout=1,
                )
                hooks = dict(hooks=dict(PreToolUse=[dict(hooks=[handler])]))
                write(self.home / ".codex/hooks.json", json.dumps(hooks))

                # Act
                output = json.dumps(self.run_hook(bridge, "PreToolUse", event))

                # Assert
                self.assertNotIn(SECRET, output)
                for part in expected:
                    self.assertIn(part, output)
