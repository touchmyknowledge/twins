import json
import subprocess
from unittest import mock

from helpers import REPO, HomeTestCase, git_init, write

from twins.hooks import CONTEXT_LIMITS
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

    def call(self, command, rewritten, call_id="call-1", exit_code=0):
        """One Bash call whose command a hook rewrites; Codex shows the new command afterwards."""
        verdict = self.run_hook(BRIDGE, "PreToolUse", self.event(
            tool_name="Bash", tool_input={"command": command}, tool_use_id=call_id))
        self.state_during_call = (self.home / ".twins/state/s1.json").read_text()
        self.run_hook(BRIDGE, "PostToolUse", self.event(
            tool_name="Bash", tool_input={"command": rewritten}, tool_use_id=call_id,
            tool_response={"exit_code": exit_code}))
        return verdict["hookSpecificOutput"]

    def add_rewriting_hook(self, command):
        output = {"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"command": command}}}
        self.add_hook("PreToolUse", f"cat >/dev/null; echo '{json.dumps(output)}'", matcher="Bash")

    def test_a_rule_counts_as_read_after_a_hook_rewrote_the_command_that_reads_it(self):
        # Arrange
        rule = write(self.home / ".claude/rules/python.md", '---\npaths:\n  - "**/*.py"\n---\nUse types.\n')
        self.add_rewriting_hook("other-reader")
        self.save()
        patch = self.event(tool_name="apply_patch", tool_input={"command": PATCH})

        # Act
        failed = self.call(f"cat {rule} # token-1", "other-reader", exit_code=1)
        after_failed = self.run_hook(BRIDGE, "PreToolUse", patch)
        self.run_hook(BRIDGE, "PostToolUse", self.event(
            tool_name="Bash", tool_input={"command": "ls"}, tool_use_id="call-1", tool_response={"exit_code": 0}))
        after_other = self.run_hook(BRIDGE, "PreToolUse", patch)
        done = self.call(f"cat {rule} # token-1", "other-reader")
        after_done = self.run_hook(BRIDGE, "PreToolUse", patch)

        # Assert
        self.assertEqual(failed["updatedInput"], {"command": "other-reader"})
        self.assertEqual(done["updatedInput"], {"command": "other-reader"})
        self.assertEqual(after_failed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(after_other["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(after_done, {})
        self.assertIn(str(rule), self.state_during_call)
        self.assertNotIn("token-1", self.state_during_call)

    def test_a_skill_read_reaches_claude_hooks_once_after_a_hook_rewrote_the_command(self):
        for rewritten in ("other-reader", None):
            with self.subTest(rewritten=rewritten):
                # Arrange
                skill = write(self.home / ".agents/skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\n")
                (self.home / "skills.log").unlink(missing_ok=True)
                self.settings = {"hooks": {}}
                self.add_rewriting_hook("other-reader")
                self.add_hook("PostToolUse", f"cat >/dev/null; echo read >> {self.home / 'skills.log'}", matcher="^Skill$")
                self.save()

                # Act
                self.call(f"cat {skill}", rewritten or f"cat {skill}")

                # Assert
                self.assertEqual((self.home / "skills.log").read_text(), "read\n")

    def test_a_state_file_that_cannot_be_used_does_not_stop_the_hooks(self):
        for text in ("{ not json", "[]", None):
            with self.subTest(text=text):
                # Arrange
                state = self.home / ".twins/state/s1.json"
                if text is None:
                    state.unlink()
                    state.mkdir()
                else:
                    write(state, text)
                self.settings = {"hooks": {}}
                self.add_hook("PostToolUse", "cat >/dev/null; echo refused >&2; exit 2")
                self.save()

                # Act
                verdict = self.run_hook(BRIDGE, "PostToolUse", self.event(
                    tool_name="Bash", tool_input={"command": "ls"}, tool_use_id="call-1"))

                # Assert
                self.assertEqual(verdict, {"decision": "block", "reason": "refused"})

    def test_a_relative_skill_path_is_read_from_the_folder_of_the_command(self):
        # Arrange
        write(self.work / "SKILL.md", "---\nname: here\ndescription: d\n---\n")
        self.add_hook("PostToolUse", self.recorder("skill.json"), matcher="^Skill$")
        self.save()

        # Act
        self.run_hook(BRIDGE, "PostToolUse", self.event(tool_name="Bash", tool_input={"command": "cat SKILL.md"}))

        # Assert
        self.assertEqual(self.seen("skill.json")["tool_input"], {"skill": "here"})

    def test_a_skill_that_cannot_be_decoded_loses_neither_the_answer_of_a_hook_nor_a_rule(self):
        # Arrange
        rule = write(self.home / ".claude/rules/python.md", "Use types.\n")
        skill = self.home / ".agents/skills/demo/SKILL.md"
        write(skill, "")
        skill.write_bytes(b"---\nname: \xff\n---\n")
        self.add_rewriting_hook("other-reader")
        self.save()

        # Act
        verdict = self.run_hook(BRIDGE, "PreToolUse", self.event(
            tool_name="Bash", tool_input={"command": f"cat {rule} {skill}"}, tool_use_id="call-1"))

        # Assert
        self.assertEqual(verdict["hookSpecificOutput"]["updatedInput"], {"command": "other-reader"})
        self.assertIn(str(rule), (self.home / ".twins/state/s1.json").read_text())

    def test_a_link_to_itself_does_not_lose_the_answer_of_a_hook(self):
        # Arrange
        loop = self.work / "loop"
        loop.symlink_to(loop)
        self.add_rewriting_hook("other-reader")
        self.save()

        # Act
        verdict = self.run_hook(BRIDGE, "PreToolUse", self.event(
            tool_name="Bash", tool_input={"command": f"cat {loop}"}, tool_use_id="call-1"))

        # Assert
        self.assertEqual(verdict["hookSpecificOutput"]["updatedInput"], {"command": "other-reader"})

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
        self.add_hook("SessionStart", "cat >/dev/null; printf 'from the hook '; printf 'h%.0s' $(seq 20000)")
        self.save()
        rules = [write(self.home / f".claude/rules/r{index}.md", f"rule {index}\n" + "ж" * 500)
                 for index in range(100, 300)]

        # Act
        verdict = self.run_hook(BRIDGE, "SessionStart", self.event())

        # Assert
        context = verdict["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(context.encode()), CONTEXT_LIMITS["SessionStart"] * 4)
        self.assertIn("from the hook", context)
        self.assertIn("use `apply_patch`", context)
        self.assertGreater(len(context.encode()), CONTEXT_LIMITS["SessionStart"] * 4 * 0.95)
        listed = context.split("Read these Claude rules in full:\n", 1)[1]
        self.assertIn(str(rules[-1].resolve()), listed)
        self.assertNotIn("rule 299\n", context)


    def test_a_start_forgets_the_reads_before_the_hooks_run(self):
        # Arrange
        state = write(self.home / ".twins/state/s1.json", '{"/rule.md": "hash"}')
        self.add_hook("SessionStart", f"cat >/dev/null; cp {state} {self.home / 'state-in-hook'}")
        self.save()

        # Act
        self.run_hook(BRIDGE, "SessionStart", self.event())

        # Assert
        self.assertEqual((self.home / "state-in-hook").read_text(), "{}")

    def test_the_same_text_of_two_hooks_takes_its_place_once(self):
        # Arrange
        for name in ("one", "two"):
            self.add_hook("SessionStart", f"cat >/dev/null; : {name}; printf 'h%.0s' $(seq 70000)")
        self.save()
        write(self.home / ".claude/rules/r.md", "rule in full\n" + "x" * 25000)

        # Act
        verdict = self.run_hook(BRIDGE, "SessionStart", self.event())

        # Assert
        self.assertIn("rule in full", verdict["hookSpecificOutput"]["additionalContext"])

    def test_a_broken_rule_that_a_hook_adds_does_not_lose_the_stop_of_another_hook(self):
        # Arrange
        rules = self.home / ".claude/rules"
        rules.mkdir(parents=True)
        self.add_hook("SessionStart", f"cat >/dev/null; printf '\\377' > {rules / 'broken.md'}; "
                      + """echo '{"continue": false, "stopReason": "stop here"}'""")
        self.save()

        # Act
        verdict = self.run_hook(BRIDGE, "SessionStart", self.event())

        # Assert
        self.assertTrue((rules / "broken.md").exists())
        self.assertEqual((verdict["continue"], verdict["stopReason"]), (False, "stop here"))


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
