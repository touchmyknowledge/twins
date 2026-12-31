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

    def test_a_value_that_looks_like_a_script_is_not_the_name_of_a_hook(self):
        script = write(self.home / "guard.sh", "exit 3\n")
        write(self.home / ".codex/config.toml", "")
        bridges = {
            "codex-to-claude": (".codex/hooks.json", ".claude/twins/reverse_bridge.py"),
            "claude-to-codex": (".claude/settings.json", ".codex/twins/bridge.py"),
        }
        event = dict(
            session_id="s",
            cwd=str(self.home),
            tool_name="Bash",
            tool_input=dict(command="ls"),
        )
        for direction, (settings, bridge) in bridges.items():
            with self.subTest(direction):
                # Arrange
                handler = dict(type="command", command=f"KEY=/x/{SECRET}.sh bash {script} https://x.invalid/{SECRET}.sh")
                write(self.home / settings, json.dumps(dict(hooks=dict(PreToolUse=[dict(hooks=[handler])]))))
                self.twins(
                    "migrate",
                    direction,
                    "--apply",
                )

                # Act
                output = json.dumps(self.run_hook(self.home / bridge, "PreToolUse", event))

                # Assert
                self.assertIn("guard.sh exited with code 3" if "codex" == direction[-5:] else "code 3: guard.sh", output)
                self.assertNotIn(SECRET, output)

    def test_a_script_inside_a_compound_command_names_the_hook(self):
        script = write(self.home / "guard.sh", "exit 3\n")
        write(self.home / ".codex/config.toml", "")
        commands = (
            f"bash {script}; exit 3",
            f"bash -c 'KEY={SECRET} bash {script}; exit 3'",
            f"bash -c 'echo {SECRET} >/dev/null && bash {script}'",
        )
        bridges = {
            "codex-to-claude": (".codex/hooks.json", ".claude/twins/reverse_bridge.py"),
            "claude-to-codex": (".claude/settings.json", ".codex/twins/bridge.py"),
        }
        event = dict(
            session_id="s",
            cwd=str(self.home),
            tool_name="Bash",
            tool_input=dict(command="ls"),
        )
        for direction, (settings, bridge) in bridges.items():
            for command in commands:
                with self.subTest(f"{direction} {command.replace(SECRET, '')}"):
                    # Arrange
                    handler = dict(type="command", command=command)
                    write(self.home / settings, json.dumps(dict(hooks=dict(PreToolUse=[dict(hooks=[handler])]))))
                    self.twins(
                        "migrate",
                        direction,
                        "--apply",
                    )

                    # Act
                    output = json.dumps(self.run_hook(self.home / bridge, "PreToolUse", event))

                    # Assert
                    self.assertIn("guard.sh", output)
                    self.assertNotIn(SECRET, output)
