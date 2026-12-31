import json
import time

from helpers import HomeTestCase, build_claude, git_init, write

DIRECTIONS = {
    "claude-to-codex": (".claude/settings.json", ".codex/twins/bridge.py", ".codex/hooks.json"),
    "codex-to-claude": (".codex/hooks.json", ".claude/twins/reverse_bridge.py", ".claude/settings.json"),
}


class HookLimitTests(HomeTestCase):
    def migrate(self, direction, *handlers, event="PreToolUse"):
        source, _, _ = DIRECTIONS[direction]
        write(self.home / ".codex/config.toml", "")
        write(self.home / source, json.dumps(dict(hooks={event: [dict(hooks=list(handlers))]})))
        _, report = self.twins(
            "migrate",
            direction,
            "--apply",
        )
        return report

    def run_event(self, direction, event="PreToolUse"):
        payload = dict(
            session_id="s",
            cwd=str(self.home),
            tool_name="Bash",
            tool_input=dict(command="ls"),
        )
        return self.run_hook(self.home / DIRECTIONS[direction][1], event, payload).get("hookSpecificOutput", {})

    def test_a_failed_guard_that_must_block_denies_the_call(self):
        failures = {
            "exit code": dict(command="exit 1"),
            "timeout": dict(command="sleep 20", timeout=1),
            "broken JSON": dict(command="echo {bad}"),
        }
        for direction in DIRECTIONS:
            for label, failure in failures.items():
                for policy, decision in (("block", "deny"), ("continue", None)):
                    with self.subTest(f"{direction} {label} {policy}"):
                        # Arrange
                        self.migrate(direction, dict(failure, type="command", onFailure=policy))

                        # Act
                        output = self.run_event(direction)

                        # Assert
                        self.assertEqual(output.get("permissionDecision"), decision)

    def test_hooks_of_one_event_run_at_the_same_time_and_every_refusal_counts(self):
        for direction in DIRECTIONS:
            with self.subTest(direction):
                # Arrange
                handlers = [dict(type="command", command=f"sleep 1; echo no{index} >&2; exit 2") for index in range(6)]
                self.migrate(direction, *handlers)

                # Act
                started = time.monotonic()
                output = self.run_event(direction)
                spent = time.monotonic() - started

                # Assert
                self.assertLess(spent, 5)
                for index in range(6):
                    self.assertIn(f"no{index}", output["permissionDecisionReason"])

    def test_a_hook_has_the_time_both_clients_give_it(self):
        for direction, (_, bridge, target) in DIRECTIONS.items():
            with self.subTest(direction):
                # Arrange
                self.migrate(direction)
                handlers = json.loads((self.home / target).read_text())["hooks"]
                source = (self.home / bridge).with_name("hook_runner.py").read_text()
                namespace = {"__name__": "runner"}
                exec(compile(source, bridge, "exec"), namespace)

                # Act
                outer = {event: groups[-1]["hooks"][-1]["timeout"] for event, groups in handlers.items()}

                # Assert
                self.assertEqual(namespace["DEFAULT_TIMEOUT"], 600)
                self.assertEqual(outer.pop("SessionEnd"), 3)
                self.assertLess(namespace["get_time_limit"]("SessionEnd"), 3)
                for event, timeout in outer.items():
                    self.assertGreaterEqual(namespace["get_time_limit"](event), 600)
                    self.assertGreater(timeout, namespace["get_time_limit"](event))

    def test_an_async_hook_neither_delays_nor_refuses(self):
        for direction in DIRECTIONS:
            with self.subTest(direction):
                # Arrange
                mark = self.home / "ran"
                mark.unlink(missing_ok=True)
                command = f"sleep 1; touch {mark}; exit 2"
                self.migrate(direction, {"type": "command", "command": command, "async": True})

                # Act
                output = self.run_event(direction)
                ran_at_once = mark.exists()
                deadline = time.monotonic() + 15
                while not mark.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)

                # Assert
                self.assertEqual(output, {})
                self.assertFalse(ran_at_once)
                self.assertTrue(mark.exists())

    def test_a_hook_that_stops_the_session_refuses_the_call(self):
        answers = (
            '{"continue": false, "stopReason": "enough"}',
            '{"hookSpecificOutput": {"permissionDecision": "defer", "permissionDecisionReason": "enough"}}',
        )
        for direction, index in (("claude-to-codex", 0), ("claude-to-codex", 1), ("codex-to-claude", 0)):
            with self.subTest(f"{direction} {index}"):
                # Arrange
                self.migrate(direction, dict(type="command", command=f"echo '{answers[index]}'"))

                # Act
                result = self.run_event(direction)

                # Assert
                self.assertEqual((result["permissionDecision"], result["permissionDecisionReason"]), ("deny", "enough"))

    def run_raw(self, direction, event, **fields):
        payload = dict(fields, session_id="s", cwd=str(self.home))
        return self.run_hook(self.home / DIRECTIONS[direction][1], event, payload)

    def test_a_broken_hook_does_not_lose_the_refusal_of_another(self):
        refusal = dict(type="command", command="echo no >&2; exit 2")
        broken = {
            "no command": dict(type="command"),
            "not UTF-8": dict(type="command", command="printf '\\351'"),
            "async that reads nothing": {"type": "command", "command": "sleep 3", "async": True},
        }
        for direction in DIRECTIONS:
            for label, handler in broken.items():
                with self.subTest(f"{direction} {label}"):
                    # Arrange
                    self.migrate(direction, handler, refusal)

                    # Act
                    started = time.monotonic()
                    command = dict(command="x" * 300_000)
                    output = self.run_raw(direction, "PreToolUse", tool_name="Bash", tool_input=command)
                    spent = time.monotonic() - started

                    # Assert
                    self.assertEqual(output["hookSpecificOutput"]["permissionDecisionReason"], "no")
                    self.assertLess(spent, 2.5)

    def test_a_hook_out_of_time_leaves_no_process(self):
        for direction in DIRECTIONS:
            for is_async in (False, True):
                with self.subTest(f"{direction} async: {is_async}"):
                    # Arrange
                    mark = self.home / "late"
                    command = f"(sleep 2; touch {mark}) & wait"
                    self.migrate(direction, {"type": "command", "command": command, "timeout": 1, "async": is_async})

                    # Act
                    self.run_event(direction)
                    time.sleep(2)

                    # Assert
                    self.assertFalse(mark.exists())

    def test_a_failed_stop_hook_does_not_make_the_agent_go_on(self):
        for direction in DIRECTIONS:
            for command, is_blocked in (("exit 1", False), ("echo more >&2; exit 2", True)):
                with self.subTest(f"{direction} {command}"):
                    # Arrange
                    self.migrate(direction, dict(type="command", command=command, onFailure="block"), event="Stop")

                    # Act
                    output = self.run_raw(direction, "Stop")

                    # Assert
                    self.assertEqual(output.get("decision") == "block", is_blocked)

    def test_a_refused_compaction_reaches_each_client_in_its_form(self):
        expected = {
            "claude-to-codex": ("continue", False),
            "codex-to-claude": ("decision", "block"),
        }
        for direction, (key, value) in expected.items():
            with self.subTest(direction):
                # Arrange
                self.migrate(direction, dict(type="command", command="exit 1", onFailure="block"), event="PreCompact")

                # Act
                output = self.run_raw(direction, "PreCompact")

                # Assert
                self.assertEqual(output[key], value)

    def test_a_stop_at_the_start_keeps_the_rules(self):
        # Arrange
        write(self.home / ".claude/rules/one.md", "Rule one.\n")
        command = """echo '{"continue": false, "stopReason": "enough"}'"""
        self.migrate("claude-to-codex", dict(type="command", command=command), event="SessionStart")

        # Act
        output = self.run_raw("claude-to-codex", "SessionStart")

        # Assert
        self.assertEqual((output["continue"], output["stopReason"]), (False, "enough"))
        self.assertIn("Rule one.", output["hookSpecificOutput"]["additionalContext"])

    def test_the_same_hook_in_two_settings_files_runs_once_and_args_are_passed(self):
        # Arrange
        project = git_init(self.home / "project")
        mark = self.home / "count"
        handler = dict(type="command", command="/bin/sh", args=["-c", f"echo x >> {mark}"])
        self.migrate("claude-to-codex", handler)
        settings = json.dumps(dict(hooks=dict(PreToolUse=[dict(hooks=[handler])])))
        write(project / ".claude/settings.json", settings)
        config = self.home / ".codex/config.toml"
        config.write_text(config.read_text() + f'[projects."{project}"]\ntrust_level = "trusted"\n')

        # Act
        event = dict(session_id="s", cwd=str(project), tool_name="Bash", tool_input=dict(command="ls"))
        self.run_hook(self.home / ".codex/twins/bridge.py", "PreToolUse", event)

        # Assert
        self.assertEqual(mark.read_text(), "x\n")

    def test_the_report_reads_project_and_toml_hooks_and_survives_a_broken_plugin(self):
        # Arrange
        build_claude(self.home)
        project = git_init(self.home / "project")
        guard = json.dumps(dict(hooks=dict(PreToolUse=[dict(hooks=[dict(type="http", url="x")])])))
        for path in (".claude/settings.local.json", ".codex/hooks.json"):
            write(project / path, guard)
        broken = write(self.home / "plugin-cache/tools/hooks/hooks.json", "{,}")
        write(self.home / ".codex/config.toml", '[[hooks.PreToolUse]]\nmatcher = "x"\n')
        expected = {
            "claude-to-codex": (str(project / ".claude/settings.local.json"), str(broken)),
            "codex-to-claude": (str(project / ".codex/hooks.json"), "config.toml hooks.PreToolUse"),
        }
        for direction, parts in expected.items():
            with self.subTest(direction):
                # Act
                code, report = self.twins(
                    "migrate",
                    direction,
                    "--project",
                    str(project),
                )

                # Assert
                self.assertEqual(code, 0, self.last_stderr)
                items = " ".join(item for item, _ in report["not_migrated"])
                for part in parts:
                    self.assertIn(part, items)

    def test_the_report_names_what_a_bridge_cannot_run(self):
        secret = "made-up-secret"
        handlers = [
            dict(type="http", url=f"https://x.invalid/{secret}"),
            dict(type="prompt", prompt=secret),
            {"type": "command", "command": f"echo {secret}", "if": f"Bash({secret})"},
            {"type": "command", "command": "true", "async": True},
            dict(type="command", command="true"),
        ]
        for direction in DIRECTIONS:
            with self.subTest(direction):
                # Act
                report = self.migrate(direction, *handlers)
                other = self.migrate(direction, handlers[-1], event="Notification")

                # Assert
                items = " ".join(item for item, _ in report["not_migrated"])
                for part in ("PreToolUse: http", "PreToolUse: prompt", "PreToolUse: if", "PreToolUse: async"):
                    self.assertIn(part, items)
                self.assertNotIn(secret, json.dumps(report))
                self.assertEqual(sum("hooks." in item for item, _ in report["not_migrated"]), 4)
                self.assertIn("hooks.Notification", " ".join(item for item, _ in other["not_migrated"]))
