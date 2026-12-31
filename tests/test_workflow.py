import json
import os
import shutil
import subprocess
import sys
import unittest

from helpers import REPO, HomeTestCase, git_init, write

RUNNER = REPO / "runtime/workflow.mjs"
# It joins messages that wait together, as Claude can. A file hold-STAGE-N makes worker N wait at a stage
# until so many workers have started; a wait that runs out is logged as late.
FAKE_CLAUDE = """
import atexit, json, os, pathlib, select, sys, time
home, stdin = pathlib.Path(os.environ["HOME"]), open(0, "rb", buffering=0)
def log(text, name="events.log"):
    with (home / name).open("a") as file:
        file.write(text + "\\n")
def has(name):
    return (home / name).exists()
def read():
    return json.loads(stdin.readline())["message"]["content"]
def hold(stage):
    file = home / f"hold-{stage}-{number}"
    if not file.exists():
        return
    count, seconds = map(float, file.read_text().split())
    deadline = time.monotonic() + seconds
    while (home / "events.log").read_text().count("start ") < count:
        if time.monotonic() > deadline:
            return log(f"late {stage} {number}")
        time.sleep(0.01)
def answer(text, **more):
    event = dict(type="result", is_error=False, num_turns=1, result=text, usage=dict(turn=text[:9]), **more)
    line = json.dumps(event, ensure_ascii=False).encode() + b"\\n"
    if not has("split") or line.isascii():
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        return
    middle = next(place for place, byte in enumerate(line) if byte > 127) + 1
    os.write(1, line[:middle])
    time.sleep(0.2)
    os.write(1, line[middle:])
number = 1
while True:
    try:
        (home / f"worker-{number}").mkdir()
        break
    except FileExistsError:
        number += 1
model = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else "default"
(home / f"argv-{number}").write_text(json.dumps(sys.argv[1:]))
log(f"start {number} {model}")
atexit.register(log, f"end {number}")
(home / f"warmup-{number}").write_text(read())
if has("crash"):
    sys.exit(1)
hold("warm")
if select.select([0], [], [], 0)[0]:
    answer("joined")
    sys.exit(0)
log(f"warm {number}")
if has("cold"):
    print(json.dumps(dict(type="result", is_error=True, result="limit")), flush=True)
    stdin.read()
    sys.exit(0)
if has("refused"):
    print(json.dumps(dict(type="result", is_error=False, num_turns=0, result="")), flush=True)
    stdin.read()
    sys.exit(0)
answer("ready")
if has("single"):
    sys.exit(0)
task = read()
log(task, "calls.log")
if has("fail-" + task):
    sys.exit(1)
hold("end")
if has("large-step"):
    print(json.dumps(dict(type="user", text="x" * 21 * 1024 * 1024)), flush=True)
answer("x" * 21 * 1024 * 1024 if has("large-answer") else "done " + task,
       **(json.loads((home / "answer").read_text()) if has("answer") else {}))
for name, kind in (("notify", "task-notification"), ("peer", "peer")):
    if has(name):
        more = json.loads((home / name).read_text())
        answer("later " + task, origin=dict(kind=kind), **more)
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
        fake = write(self.home / "bin/fake.py", FAKE_CLAUDE)
        self.claude = write(self.home / "bin/claude", f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
        os.chmod(self.claude, 0o755)
        self.script = write(self.home / "flows/review.js", SCRIPT)

    def run_workflow(self, names, output, resume=None, parallel="1", cache="5m"):
        command = ["node", str(RUNNER), "--script", str(self.script), "--args", names,
                   "--output", str(self.home / output / "result.json"), "--max-parallel", parallel,
                   "--claude", str(self.claude), "--python", sys.executable,
                   "--managed-mcp", str(self.home / "managed-mcp.json")]
        if resume:
            command += ["--resume-from", str(self.home / resume)]
        env = dict(os.environ, HOME=str(self.home), CLAUDE_CODE_PROMPT_CACHE_TTL=cache)
        return subprocess.run(command, cwd=self.repo, capture_output=True, text=True, env=env, timeout=60)

    def run_record(self, output):
        return json.loads((self.home / output / "run.json").read_text())

    def calls(self):
        return (self.home / "calls.log").read_text().split()

    def get_events(self):
        return (self.home / "events.log").read_text().splitlines()

    def get_starts(self):
        return [event for event in self.get_events() if event.startswith("start")]

    def get_late(self):
        return [event for event in self.get_events() if event.startswith("late")]

    def get_argv(self, number):
        return json.loads((self.home / f"argv-{number}").read_text())

    def test_the_task_goes_after_a_first_turn_that_is_the_same_for_all(self):
        # Arrange
        names = "a,b"

        # Act
        result = self.run_workflow(names, "out1")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        warmups = [(self.home / f"warmup-{number}").read_text() for number in (1, 2)]
        self.assertEqual(warmups[0], warmups[1])
        self.assertIn("next message", warmups[0])
        self.assertEqual(self.get_argv(1), self.get_argv(2))
        saved = json.loads((self.home / "out1/001.json").read_text())
        self.assertEqual((saved["result"], saved["warmup_usage"]), ("done a", {"turn": "ready"}))

    def test_workers_get_no_mcp_servers_unless_the_administrator_set_them(self):
        for managed in (False, True):
            with self.subTest(managed=managed):
                # Arrange
                if managed:
                    write(self.home / "managed-mcp.json", "{}")

                # Act
                result = self.run_workflow("a", f"out-{managed}")

                # Assert
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual("--strict-mcp-config" in self.get_argv(2 if managed else 1), not managed)

    def test_equal_workers_start_only_after_the_warm_up_of_the_first(self):
        # Arrange
        write(self.home / "hold-warm-1", "2 0.7")

        # Act
        result = self.run_workflow("a,b,c", "out1", parallel="3")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.get_events()[:3], ["start 1 default", "late warm 1", "warm 1"])

    def test_equal_workers_run_together_after_the_warm_up(self):
        # Arrange
        write(self.home / "hold-end-1", "3 10")
        write(self.home / "hold-warm-2", "3 10")

        # Act
        result = self.run_workflow("a,b,c", "out1", parallel="3")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.get_late(), [])

    def test_a_worker_that_waits_for_a_warm_up_leaves_its_place_to_another(self):
        # Arrange
        write(self.script, SCRIPT.replace("agent(name)", "agent(name, { model: name[0] })"))
        write(self.home / "hold-warm-1", "2 10")

        # Act
        result = self.run_workflow("x1,x2,y1", "out1", parallel="2")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.get_late(), [])
        self.assertEqual({start[-1] for start in self.get_starts()[:2]}, {"x", "y"})

    def test_no_more_workers_run_at_once_than_allowed(self):
        # Arrange
        write(self.script, SCRIPT.replace("agent(name)", "agent(name, { model: name })"))
        write(self.home / "hold-warm-1", "3 0.7")
        write(self.home / "hold-warm-2", "3 0.7")

        # Act
        result = self.run_workflow("x,y,z", "out1", parallel="2")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        events = self.get_events()
        third = events.index(self.get_starts()[2])
        self.assertTrue([event for event in events[:third] if event.startswith("end")], events)

    def test_a_group_warms_up_again_only_when_the_cache_is_too_old(self):
        for lifetime, late in (("5m", []), ("0m", ["late warm 2"])):
            with self.subTest(lifetime=lifetime):
                # Arrange
                for path in [*self.home.glob("worker-*"), self.home / "events.log"]:
                    path.rmdir() if path.is_dir() else path.unlink(missing_ok=True)
                write(self.script, "await agent('a'); return " + SCRIPT.split("await ", 1)[1].split(";")[0]
                      .replace("names", "args.split(',')") + ";\n")
                write(self.home / "hold-warm-2", "3 0.7" if late else "3 10")

                # Act
                result = self.run_workflow("b,c", f"out-{lifetime}", parallel="2", cache=lifetime)

                # Assert
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.get_late(), late)

    def test_a_worker_that_ends_does_not_end_the_warm_up_of_another(self):
        # Arrange: the first ends while the second warms up
        write(self.home / "hold-end-1", "2 10")
        write(self.home / "hold-warm-2", "3 0.7")

        # Act
        result = self.run_workflow("a,b,c", "out1", parallel="2", cache="0m")

        # Assert
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.get_late(), ["late warm 2"])

    def test_an_agent_that_gets_its_place_during_a_stop_does_not_start(self):
        # Arrange
        write(self.script, "Promise.resolve().then(() => agent('a')).catch(() => {}); throw new Error('stop');\n")

        # Act
        result = self.run_workflow("-", "out1")

        # Assert
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.home / "events.log").exists())

    def test_the_last_answer_counts_after_a_background_command(self):
        filled = {"code": "42"}
        for name, first, later, expected in (
            ("plain", None, {}, "later a"),
            ("schema", {"code": ""}, {"structured_output": filled}, filled),
            ("remark", filled, {}, filled),
        ):
            with self.subTest(name):
                # Arrange
                config = "" if name == "plain" else ", { schema: { type: 'object' } }"
                write(self.script, SCRIPT.replace("agent(name)", f"agent(name{config})"))
                write(self.home / "answer", json.dumps({"structured_output": first, "total_cost_usd": 1}))
                write(self.home / "notify", json.dumps(dict(later, total_cost_usd=3)))

                # Act
                result = self.run_workflow("a", f"out-{name}")

                # Assert
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((self.home / f"out-{name}/result.json").read_text()), {"out": [expected]})
                self.assertEqual(json.loads((self.home / f"out-{name}/001.json").read_text())["total_cost_usd"], 3)

    def test_a_first_worker_that_fails_ends_the_run_before_the_others_start(self):
        for failure, message in (("crash", "exit 1"), ("cold", "warm-up failed"), ("refused", "warm-up failed")):
            with self.subTest(failure):
                # Arrange
                (self.home / "events.log").unlink(missing_ok=True)
                write(self.home / failure, "")

                # Act
                result = self.run_workflow("a,b,c", f"out-{failure}", parallel="3")
                (self.home / failure).unlink()

                # Assert
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertEqual(len(self.get_starts()), 1)
                self.assertFalse((self.home / "calls.log").exists())
                self.assertFalse(self.run_record(f"out-{failure}")["complete"])

    def test_a_worker_without_an_answer_or_with_a_huge_one_fails_the_run(self):
        for failure, message in (("single", "no answer to the task"), ("large-answer", "exceeded limit")):
            with self.subTest(failure):
                # Arrange
                write(self.home / failure, "")

                # Act
                result = self.run_workflow("a", f"out-{failure}")
                (self.home / failure).unlink()

                # Assert
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)

    def test_other_output_of_a_worker_does_not_change_its_answer(self):
        for case in ("peer", "large-step", "split"):
            with self.subTest(case):
                # Arrange
                write(self.home / case, "{}")

                # Act
                result = self.run_workflow("жук", f"out-{case}")
                (self.home / case).unlink()

                # Assert
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((self.home / f"out-{case}/result.json").read_text()), {"out": ["done жук"]})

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
