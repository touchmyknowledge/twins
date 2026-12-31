import json
import subprocess
from unittest import mock

from helpers import REPO, HomeTestCase, git_init, write

from twins.plan import load_runtime_shared

BRIDGE = REPO / "runtime/bridge.py"
PATCH = "*** Begin Patch\n*** Add File: src/app.py\n+print(1)\n*** End Patch\n"


class ForwardBridgeTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.work = git_init(self.home / "work")
        self.settings = {"hooks": {}}

    def add_hook(self, event, command, matcher=None, settings=None):
        group = {"hooks": [{"type": "command", "command": command}]}
        if matcher is not None:
            group["matcher"] = matcher
        target = self.settings if settings is None else settings
        target["hooks"].setdefault(event, []).append(group)

    def save(self, path=None, settings=None):
        write(path or self.home / ".claude/settings.json", json.dumps(settings or self.settings))

    def event(self, **fields):
        return dict({"session_id": "s1", "cwd": str(self.work)}, **fields)

    def recorder(self, name):
        return f"cat > {self.home / name}"

    def seen(self, name):
        return json.loads((self.home / name).read_text())

    def trust_work(self):
        write(self.home / ".codex/config.toml",
              f'[projects.{json.dumps(str(self.work))}]\ntrust_level = "trusted"\n')

    def test_a_path_scoped_rule_blocks_a_patch_until_it_is_read_again_after_a_change(self):
        # Arrange
        rule = write(self.home / ".claude/rules/python.md", '---\npaths:\n  - "**/*.py"\n---\nUse types.\n')
        self.save()
        patch = self.event(tool_name="apply_patch", tool_input={"command": PATCH})
        read = self.event(tool_name="Bash", tool_input={"command": f"cat {rule}"},
                          tool_response={"exit_code": 0})

        # Act
        before = self.run_hook(BRIDGE, "PreToolUse", patch)
        self.run_hook(BRIDGE, "PostToolUse", read)
        after_read = self.run_hook(BRIDGE, "PreToolUse", patch)
        rule.write_text(rule.read_text() + "Also test.\n")
        after_change = self.run_hook(BRIDGE, "PreToolUse", patch)

        # Assert
        self.assertEqual(before["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(str(rule), before["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(after_read, {})
        self.assertEqual(after_change["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_hook_that_rewrites_commands_does_not_hide_the_read_of_a_rule_or_a_skill(self):
        # Arrange
        rule = write(self.home / ".claude/rules/python.md", '---\npaths:\n  - "**/*.py"\n---\nUse types.\n')
        skill = write(self.home / ".agents/skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\n")
        other = write(self.work / "notes.md", "notes\n")
        output = {"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"command": "other-reader"}}}
        self.add_hook("PreToolUse", f"cat >/dev/null; echo '{json.dumps(output)}'", matcher="Bash")
        self.save()
        expected = {
            f"cat {rule}": False,
            f"cat {skill}": False,
            f"cat {rule} && cat {skill}": False,
            f"cat {other}": True,
            f"cat {rule}; rm {other}": True,
            f"cat {rule} > {other}": True,
            f"cat {rule} $(rm {other})": True,
            f"cat {rule} | sh": True,
            f"cat {rule} & rm {other}": True,
        }

        # Act
        rewritten = {}
        for command in expected:
            verdict = self.run_hook(BRIDGE, "PreToolUse", self.event(tool_name="Bash",
                                                                      tool_input={"command": command}))
            rewritten[command] = "updatedInput" in verdict.get("hookSpecificOutput", {})

        # Assert
        self.assertEqual(rewritten, expected)

    def test_claude_ask_deny_and_block_each_become_a_codex_deny(self):
        outputs = {
            "ask": {"hookSpecificOutput": {"permissionDecision": "ask", "permissionDecisionReason": "R ask"}},
            "deny": {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "R deny"}},
            "block": {"decision": "block", "reason": "R block"},
        }
        for kind, output in outputs.items():
            with self.subTest(kind=kind):
                # Arrange
                self.settings = {"hooks": {}}
                self.add_hook("PreToolUse", f"cat >/dev/null; echo '{json.dumps(output)}'")
                self.save()

                # Act
                verdict = self.run_hook(BRIDGE, "PreToolUse", self.event(tool_name="Bash",
                                                                          tool_input={"command": "ls"}))

                # Assert
                self.assertEqual(verdict["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertEqual(verdict["hookSpecificOutput"]["permissionDecisionReason"], f"R {kind}")

    def test_codex_tool_names_reach_claude_hooks_under_claude_names(self):
        cases = [
            ("request_user_input", {"questions": [{"title": "Go?"}]}, "AskUserQuestion"),
            ("send_message", {"target": "agent-1"}, "SendMessage"),
            ("interrupt_agent", {"id": "agent-1"}, "TaskStop"),
        ]
        for codex_tool, tool_input, claude_tool in cases:
            with self.subTest(tool=codex_tool):
                # Arrange
                self.settings = {"hooks": {}}
                self.add_hook("PreToolUse", self.recorder("seen.json"), matcher=f"^{claude_tool}$")
                self.save()

                # Act
                self.run_hook(BRIDGE, "PreToolUse", self.event(tool_name=codex_tool, tool_input=tool_input))

                # Assert
                self.assertEqual(self.seen("seen.json")["tool_name"], claude_tool)

    def test_reading_a_skill_file_reaches_claude_hooks_as_a_skill_event(self):
        # Arrange
        skill = write(self.home / ".agents/skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\n")
        self.add_hook("PostToolUse", self.recorder("skill.json"), matcher="^Skill$")
        self.save()

        # Act
        self.run_hook(BRIDGE, "PostToolUse", self.event(tool_name="Bash", tool_input={"command": f"cat {skill}"}))

        # Assert
        self.assertEqual(self.seen("skill.json")["tool_input"], {"skill": "demo"})

    def test_plugin_hooks_run_with_the_plugin_root(self):
        # Arrange
        plugin = self.home / "plugins/tools"
        write(plugin / "hooks/hooks.json", json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": f"echo \"$CLAUDE_PLUGIN_ROOT\" > {self.home / 'root.txt'}"}]}]}}))
        write(self.home / ".claude/plugins/installed_plugins.json",
              json.dumps({"plugins": {"tools@market": [{"installPath": str(plugin)}]}}))
        self.settings["enabledPlugins"] = {"tools@market": True}
        self.save()

        # Act
        self.run_hook(BRIDGE, "UserPromptSubmit", self.event(prompt="hi"))

        # Assert
        self.assertEqual((self.home / "root.txt").read_text().strip(), str(plugin))

    def test_project_claude_hooks_run_only_in_a_project_codex_trusts(self):
        # Arrange
        self.save()
        project = {"hooks": {}}
        self.add_hook("UserPromptSubmit", f"touch {self.home / 'project-ran'}", settings=project)
        self.save(self.work / ".claude/settings.json", project)

        # Act
        self.run_hook(BRIDGE, "UserPromptSubmit", self.event(prompt="hi"))
        untrusted = (self.home / "project-ran").exists()
        self.trust_work()
        self.run_hook(BRIDGE, "UserPromptSubmit", self.event(prompt="hi"))

        # Assert
        self.assertFalse(untrusted)
        self.assertTrue((self.home / "project-ran").exists())

    def test_a_star_matcher_matches_every_tool_and_a_bad_matcher_is_reported(self):
        # Arrange
        self.add_hook("PreToolUse", f"touch {self.home / 'star-ran'}", matcher="*")
        self.add_hook("PreToolUse", f"touch {self.home / 'bad-ran'}", matcher="(")
        self.save()

        # Act
        verdict = self.run_hook(BRIDGE, "PreToolUse", self.event(tool_name="Bash", tool_input={"command": "ls"}))

        # Assert
        self.assertTrue((self.home / "star-ran").exists())
        self.assertFalse((self.home / "bad-ran").exists())
        self.assertIn("invalid matcher: '('", verdict["hookSpecificOutput"]["additionalContext"])

    def test_hook_output_that_is_not_an_object_does_not_lose_a_later_denial(self):
        for output in ("[1, 2]", '{"hookSpecificOutput": null}', '"text"'):
            with self.subTest(output=output):
                # Arrange
                self.settings = {"hooks": {}}
                self.add_hook("PreToolUse", f"cat >/dev/null; echo '{output}'")
                self.add_hook("PreToolUse", "cat >/dev/null; echo refused >&2; exit 2")
                self.save()

                # Act
                verdict = self.run_hook(BRIDGE, "PreToolUse", self.event(tool_name="Bash",
                                                                          tool_input={"command": "ls"}))

                # Assert
                self.assertEqual(verdict["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertEqual(verdict["hookSpecificOutput"]["permissionDecisionReason"], "refused")

    def test_an_invalid_settings_file_is_skipped_and_named(self):
        # Arrange
        self.trust_work()
        self.add_hook("UserPromptSubmit", f"touch {self.home / 'user-ran'}")
        self.save()
        broken = write(self.work / ".claude/settings.json", "{ not json")
        plugin = self.home / "plugins/tools"
        write(plugin / "hooks/hooks.json", "[]")
        write(self.home / ".claude/plugins/installed_plugins.json",
              json.dumps({"plugins": {"tools@market": [{"installPath": str(plugin)}]}}))
        self.settings["enabledPlugins"] = {"tools@market": True}
        self.save()

        # Act
        verdict = self.run_hook(BRIDGE, "UserPromptSubmit", self.event(prompt="hi"))

        # Assert
        self.assertTrue((self.home / "user-ran").exists())
        context = verdict["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"Twins skipped {broken.resolve()}", context)
        self.assertIn(f"Twins skipped {plugin / 'hooks/hooks.json'}", context)

    def test_session_start_context_stays_within_the_limit_and_lists_the_rest(self):
        # Arrange
        self.save()
        rules = [write(self.home / f".claude/rules/r{index}.md", f"rule {index}\n" + "x" * 15000)
                 for index in range(4)]

        # Act
        verdict = self.run_hook(BRIDGE, "SessionStart", self.event())

        # Assert
        context = verdict["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(context), 40000)
        self.assertIn("use `apply_patch`", context)
        self.assertIn("rule 0", context)
        listed = context.split("Read these Claude rules in full:\n", 1)[1]
        self.assertIn(str(rules[3].resolve()), listed)
        self.assertNotIn("rule 3", context)


class ProjectRootsTests(HomeTestCase):
    def test_a_missing_or_hanging_git_falls_back_to_the_current_folder(self):
        shared = load_runtime_shared()
        for error in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 3)):
            with self.subTest(error=type(error).__name__):
                # Arrange
                patcher = mock.patch.object(shared.subprocess, "run", side_effect=error)

                # Act
                with patcher:
                    roots = shared.project_roots(self.home)

                # Assert
                self.assertEqual(roots, [self.home])
