import json

from helpers import HomeTestCase, build_claude, build_codex, git_init, write

PATCH = "*** Begin Patch\n*** Add File: notes.txt\n+hello\n*** End Patch\n"


class BridgeTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        build_claude(self.home)
        (self.home / ".claude/CLAUDE.md").unlink()
        build_codex(self.home)
        self.work = git_init(self.home / "work")
        self.forward = self.home / ".codex/twins/bridge.py"
        self.reverse = self.home / ".claude/twins/reverse_bridge.py"

    def migrate_both(self):
        for direction in ("claude-to-codex", "codex-to-claude"):
            code, _ = self.twins("migrate", direction, "--apply")
            self.assertEqual(code, 0, self.last_stderr)

    def add_marker_hooks(self):
        """Each CLI gets a UserPromptSubmit hook that leaves a file behind when it runs."""
        settings_path = self.home / ".claude/settings.json"
        settings = json.loads(settings_path.read_text())
        settings["hooks"]["UserPromptSubmit"].append(
            {"hooks": [{"type": "command", "command": f"touch {self.home / 'claude-ran'}"}]})
        settings_path.write_text(json.dumps(settings))
        hooks_path = self.home / ".codex/hooks.json"
        hooks = json.loads(hooks_path.read_text())
        hooks["hooks"]["UserPromptSubmit"].append(
            {"hooks": [{"type": "command", "command": f"touch {self.home / 'codex-ran'}"}]})
        hooks_path.write_text(json.dumps(hooks))

    def test_a_claude_guard_denies_a_codex_patch(self):
        # Arrange
        self.migrate_both()
        event = {"session_id": "s1", "cwd": str(self.work), "tool_name": "apply_patch",
                 "tool_input": {"command": PATCH}}

        # Act
        verdict = self.run_hook(self.forward, "PreToolUse", event)

        # Assert
        specific = verdict["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("blocked by the Claude guard", specific["permissionDecisionReason"])

    def test_a_codex_guard_denies_a_claude_write(self):
        # Arrange
        self.migrate_both()
        event = {"session_id": "s1", "cwd": str(self.work), "tool_name": "Write",
                 "tool_input": {"file_path": str(self.work / "notes.txt"), "content": "hello"}}

        # Act
        verdict = self.run_hook(self.reverse, "PreToolUse", event)

        # Assert
        specific = verdict["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("blocked by the Codex guard", specific["permissionDecisionReason"])

    def test_a_codex_hook_receives_a_codex_shaped_patch(self):
        # Arrange
        self.migrate_both()
        capture = self.home / "seen.json"
        write(self.home / ".codex/hook.sh", f"cat > {capture}\n")
        event = {"session_id": "s1", "cwd": str(self.work), "tool_name": "Edit",
                 "tool_input": {"file_path": "/w/a.txt", "old_string": "one", "new_string": "two"}}

        # Act
        verdict = self.run_hook(self.reverse, "PreToolUse", event)

        # Assert
        self.assertEqual(verdict, {})
        seen = json.loads(capture.read_text())
        self.assertEqual(seen["tool_name"], "apply_patch")
        self.assertEqual(seen["tool_input"]["command"],
                         "*** Begin Patch\n*** Update File: /w/a.txt\n@@\n-one\n+two\n*** End Patch\n")

    def test_the_forward_bridge_does_not_call_the_reverse_bridge(self):
        # Arrange
        self.migrate_both()
        self.add_marker_hooks()
        event = {"session_id": "s1", "cwd": str(self.work), "prompt": "hi"}

        # Act
        self.run_hook(self.forward, "UserPromptSubmit", event)

        # Assert
        self.assertTrue((self.home / "claude-ran").exists())
        self.assertFalse((self.home / "codex-ran").exists())

    def test_the_reverse_bridge_does_not_call_the_forward_bridge(self):
        # Arrange
        self.migrate_both()
        self.add_marker_hooks()
        event = {"session_id": "s1", "cwd": str(self.work), "prompt": "hi"}

        # Act
        self.run_hook(self.reverse, "UserPromptSubmit", event)

        # Assert
        self.assertTrue((self.home / "codex-ran").exists())
        self.assertFalse((self.home / "claude-ran").exists())

    def test_project_codex_hooks_run_only_in_a_project_codex_trusts(self):
        # Arrange
        self.migrate_both()
        write(self.work / ".codex/hooks.json", json.dumps({"hooks": {"UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": f"touch {self.home / 'project-ran'}"}]}]}}))
        event = {"session_id": "s1", "cwd": str(self.work), "prompt": "hi"}
        config = self.home / ".codex/config.toml"

        # Act
        self.run_hook(self.reverse, "UserPromptSubmit", event)
        untrusted = (self.home / "project-ran").exists()
        config.write_text(config.read_text() + f'\n[projects.{json.dumps(str(self.work))}]\ntrust_level = "trusted"\n')
        self.run_hook(self.reverse, "UserPromptSubmit", event)

        # Assert
        self.assertFalse(untrusted)
        self.assertTrue((self.home / "project-ran").exists())

    def test_session_start_gives_codex_the_claude_rules_and_the_tool_table(self):
        # Arrange
        self.migrate_both()
        write(self.home / ".claude/rules/style.md", "Prefer short functions.\n")
        event = {"session_id": "s1", "cwd": str(self.work)}

        # Act
        verdict = self.run_hook(self.forward, "SessionStart", event)

        # Assert
        context = verdict["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Prefer short functions.", context)
        self.assertIn("use `apply_patch`", context)
