import json
import os
import shutil
import subprocess
import sys
import unittest

from helpers import REPO, HomeTestCase, git_init, write

RUNNER = REPO / "runtime/workflow.mjs"
FAKE_CLAUDE = f"#!{sys.executable}" + """
import json, os, pathlib, sys, time
home = pathlib.Path(os.environ["HOME"])
def log(text):
    with (home / "events.log").open("a") as file:
        file.write(text + "\\n")
def hold(stage, task):
    # A file hold-STAGE-TASK names an event that must come first; without it the stage takes a moment.
    file, deadline = home / f"hold-{stage}-{task}", time.monotonic() + 5
    time.sleep(0.3)
    while file.exists() and file.read_text() not in (home / "events.log").read_text().splitlines():
        if time.monotonic() > deadline:
            log("late " + task)
            return
        time.sleep(0.02)
def answer(text, is_error=False):
    print(json.dumps(dict(type="result", is_error=is_error, result=text, usage=dict(turn=text)), separators=(",", ":")), flush=True)
warmup, task = [json.loads(line)["message"]["content"] for line in sys.stdin]
(home / ("argv-" + task)).write_text(json.dumps(sys.argv[1:]))
(home / ("warmup-" + task)).write_text(warmup)
log("start " + task)
with (home / "calls.log").open("a") as file:
    file.write(task + "\\n")
if (home / ("fail-" + task)).exists():
    sys.exit(1)
hold("warm", task)
log("warm " + task)
answer("ready", (home / ("cold-" + task)).exists())
if (home / ("single-" + task)).exists():
    sys.exit(0)
hold("end", task)
log("end " + task)
answer("done " + task)
"""
SCRIPT = """const names = args.split(',');
const out = await parallel(names.map(name => () => agent(name)));
return { out };
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class WorkflowTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.repo = git_init(self.home / "repo")
        write(self.repo / "README.md", "repo\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
                        "-C", str(self.repo), "commit", "-q", "-m", "first"], check=True)
        self.claude = write(self.home / "bin/claude", FAKE_CLAUDE)
        os.chmod(self.claude, 0o755)
        self.script = write(self.home / "flows/review.js", SCRIPT)

    def run_workflow(self, names, output, resume=None, parallel="1"):
        command = ["node", str(RUNNER), "--script", str(self.script), "--args", names,
                   "--output", str(self.home / output / "result.json"), "--max-parallel", parallel,
                   "--claude", str(self.claude), "--python", sys.executable]
        if resume:
            command += ["--resume-from", str(self.home / resume)]
        env = dict(os.environ, HOME=str(self.home))
        return subprocess.run(command, cwd=self.repo, capture_output=True, text=True, env=env, timeout=60)

    def run_record(self, output):
        return json.loads((self.home / output / "run.json").read_text())

    def calls(self):
        return (self.home / "calls.log").read_text().split()

    def events(self):
        return (self.home / "events.log").read_text().splitlines()

    def test_the_task_goes_after_a_first_message_that_is_the_same_for_all(self):
        # Act
        result = self.run_workflow("a,b", "out1")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        warmups = [(self.home / f"warmup-{name}").read_text() for name in "ab"]
        self.assertEqual(warmups[0], warmups[1])
        self.assertIn("next message", warmups[0])
        self.assertEqual((self.home / "argv-a").read_text(), (self.home / "argv-b").read_text())
        self.assertIn("--strict-mcp-config", json.loads((self.home / "argv-a").read_text()))
        saved = json.loads((self.home / "out1/001.json").read_text())
        self.assertEqual((saved["result"], saved["warmup_usage"]), ("done a", {"turn": "ready"}))

    def test_equal_workers_wait_for_the_warm_up_of_the_first_and_then_run_together(self):
        # Arrange: the first ends only after the others have started
        write(self.home / "hold-end-a", "start c")
        write(self.home / "hold-end-b", "start c")

        # Act
        result = self.run_workflow("a,b,c", "out1", parallel="3")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        events = self.events()
        self.assertEqual(events[:2], ["start a", "warm a"])
        self.assertEqual([event for event in events if event.startswith("late")], [])

    def test_workers_with_other_arguments_do_not_wait(self):
        # Arrange
        write(self.script, SCRIPT.replace("agent(name)", "agent(name, { model: 'model-' + name })"))
        write(self.home / "hold-warm-a", "start b")
        write(self.home / "hold-warm-b", "start a")

        # Act
        result = self.run_workflow("a,b", "out1", parallel="2")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([event for event in self.events() if event.startswith("late")], [])

    def test_waiting_workers_end_when_the_first_fails(self):
        # Arrange
        write(self.home / "fail-a", "")

        # Act
        result = self.run_workflow("a,b,c", "out1", parallel="3")

        # Assert
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.calls(), ["a"])
        self.assertFalse(self.run_record("out1")["complete"])

    def test_a_failed_warm_up_or_a_missing_answer_fails_the_run(self):
        for kind, message in (("cold", "warm-up failed"), ("single", "expected 2 results, got 1")):
            with self.subTest(kind):
                # Arrange
                write(self.home / f"{kind}-{kind}", "")

                # Act
                result = self.run_workflow(kind, f"out-{kind}")

                # Assert
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)

    def test_a_failed_worker_marks_the_run_incomplete(self):
        # Arrange
        write(self.home / "fail-b", "")

        # Act
        result = self.run_workflow("a,b", "out1")

        # Assert
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(self.run_record("out1")["complete"])
        self.assertFalse((self.home / "out1/result.json").exists())

    def test_a_resume_with_changed_arguments_is_refused(self):
        # Arrange
        write(self.home / "fail-b", "")
        self.run_workflow("a,b", "out1")

        # Act
        result = self.run_workflow("a,c", "out2", resume="out1")

        # Assert
        self.assertEqual(result.returncode, 1)
        self.assertIn("Cannot resume", result.stderr)

    def test_a_resume_reuses_a_saved_response_and_returns_plain_text_results(self):
        # Arrange
        failure = write(self.home / "fail-b", "")
        self.run_workflow("a,b", "out1")
        failure.unlink()

        # Act
        result = self.run_workflow("a,b", "out2", resume="out1")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.home / "out2/result.json").read_text()), {"out": ["done a", "done b"]})
        self.assertEqual(self.calls(), ["a", "b", "b"])
        self.assertTrue(self.run_record("out2")["complete"])

    def test_a_stop_with_queued_workers_ends_the_run(self):
        # Arrange
        write(self.home / "fail-a", "")

        # Act
        result = self.run_workflow("a,b,c,d", "out1")

        # Assert
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(self.run_record("out1")["complete"])
        self.assertEqual(self.calls(), ["a"])
