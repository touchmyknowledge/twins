import json

from helpers import REPO, HomeTestCase, git_init, write

REVERSE = REPO / "runtime/reverse_bridge.py"


class ReverseBridgeTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.work = git_init(self.home / "work")
        self.hooks = {"hooks": {}}

    def add_hook(self, event, command, matcher=None):
        group = {"hooks": [{"type": "command", "command": command}]}
        if matcher is not None:
            group["matcher"] = matcher
        self.hooks["hooks"].setdefault(event, []).append(group)
        write(self.home / ".codex/hooks.json", json.dumps(self.hooks))

    def bash_event(self):
        return {"session_id": "s1", "cwd": str(self.work), "tool_name": "Bash", "tool_input": {"command": "ls"}}

    def test_a_codex_ask_reaches_claude_as_ask(self):
        # Arrange
        output = {"hookSpecificOutput": {"permissionDecision": "ask", "permissionDecisionReason": "confirm rm"}}
        self.add_hook("PreToolUse", f"cat >/dev/null; echo '{json.dumps(output)}'")

        # Act
        verdict = self.run_hook(REVERSE, "PreToolUse", self.bash_event())

        # Assert
        self.assertEqual(verdict["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(verdict["hookSpecificOutput"]["permissionDecisionReason"], "confirm rm")

    def test_a_star_matcher_matches_every_tool_and_a_bad_matcher_is_reported(self):
        # Arrange
        self.add_hook("PreToolUse", f"touch {self.home / 'star-ran'}", matcher="*")
        self.add_hook("PreToolUse", f"touch {self.home / 'bad-ran'}", matcher="[")

        # Act
        verdict = self.run_hook(REVERSE, "PreToolUse", self.bash_event())

        # Assert
        self.assertTrue((self.home / "star-ran").exists())
        self.assertFalse((self.home / "bad-ran").exists())
        self.assertIn("invalid matcher: '['", verdict["hookSpecificOutput"]["additionalContext"])

    def test_hook_output_that_is_not_an_object_does_not_lose_a_later_denial(self):
        for output in ("[1, 2]", '{"hookSpecificOutput": null}', "7"):
            with self.subTest(output=output):
                # Arrange
                self.hooks = {"hooks": {}}
                self.add_hook("PreToolUse", f"cat >/dev/null; echo '{output}'")
                self.add_hook("PreToolUse", "cat >/dev/null; echo refused >&2; exit 2")

                # Act
                verdict = self.run_hook(REVERSE, "PreToolUse", self.bash_event())

                # Assert
                self.assertEqual(verdict["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertEqual(verdict["hookSpecificOutput"]["permissionDecisionReason"], "refused")

    def test_an_invalid_hooks_file_is_skipped_and_named(self):
        # Arrange
        write(self.home / ".codex/config.toml", f'[projects.{json.dumps(str(self.work))}]\ntrust_level = "trusted"\n')
        self.add_hook("UserPromptSubmit", f"touch {self.home / 'user-ran'}")
        broken = write(self.work / ".codex/hooks.json", "{ not json")

        # Act
        verdict = self.run_hook(REVERSE, "UserPromptSubmit", {"session_id": "s1", "cwd": str(self.work)})

        # Assert
        self.assertTrue((self.home / "user-ran").exists())
        self.assertIn(f"Twins skipped {broken.resolve()}", verdict["hookSpecificOutput"]["additionalContext"])
