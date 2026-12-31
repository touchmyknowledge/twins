import json
import time

from helpers import HomeTestCase, write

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
                namespace = {"__name__": "bridge", "__file__": str(self.home / bridge)}
                source = (self.home / bridge).read_text().replace("from shared import", "from runtime.shared import")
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
        for output in ('{"continue": false, "stopReason": "enough"}',
                       '{"hookSpecificOutput": {"permissionDecision": "defer", "permissionDecisionReason": "enough"}}'):
            with self.subTest(output):
                # Arrange
                self.migrate("claude-to-codex", dict(type="command", command=f"echo '{output}'"))

                # Act
                result = self.run_event("claude-to-codex")

                # Assert
                self.assertEqual((result["permissionDecision"], result["permissionDecisionReason"]), ("deny", "enough"))

    def test_the_report_names_what_a_bridge_cannot_run(self):
        secret = "made-up-secret"
        handlers = [
            dict(type="http", url=f"https://x.invalid/{secret}"),
            dict(type="prompt", prompt=secret),
            {"type": "command", "command": f"echo {secret}", "if": f"Bash({secret})"},
            dict(type="command", command="true"),
        ]
        for direction in DIRECTIONS:
            with self.subTest(direction):
                # Act
                report = self.migrate(direction, *handlers)
                other = self.migrate(direction, handlers[-1], event="Notification")

                # Assert
                items = " ".join(item for item, _ in report["not_migrated"])
                for part in ("PreToolUse: http", "PreToolUse: prompt", "PreToolUse: if"):
                    self.assertIn(part, items)
                self.assertNotIn(secret, json.dumps(report))
                self.assertEqual(sum("hooks." in item for item, _ in report["not_migrated"]), 3)
                self.assertIn("hooks.Notification", " ".join(item for item, _ in other["not_migrated"]))
