import json
import os
import shutil
import subprocess
import sys
import unittest

from helpers import REPO, HomeTestCase, git_init, write

RUNNER = REPO / "runtime/workflow.mjs"
FAKE_CLAUDE = """#!/bin/sh
prompt=$(cat)
echo "$prompt" >> "$HOME/calls.log"
[ -e "$HOME/fail-$prompt" ] && exit 1
printf '{"is_error":false,"result":"done %s"}\\n' "$prompt"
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
