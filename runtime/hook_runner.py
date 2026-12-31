"""Run the hooks of one event the way both clients do; shared by the two bridges of Twins."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

DEFAULT_TIMEOUT = 600
MAX_AT_ONCE = 32
NEVER_BLOCKED = ("Stop", "SubagentStop", "SessionEnd")
REFUSED_BY_STOP = ("PreToolUse", "PostToolUse", "UserPromptSubmit")


def get_time_limit(event_name):
    """The time for all hooks of one event: a little less than the client gives the bridge (twins/hooks.py)."""
    return 2 if event_name == "SessionEnd" else 610


def get_hook_name(command):
    """The script of a hook; the command itself can hold a secret and does not go into a message."""
    for word in re.split(r"[\s'\"`;&|()<>]+", command):
        name = word.rpartition("/")[2]
        if "=" not in word and "://" not in word and re.fullmatch(r"[A-Za-z0-9_.-]+\.(py|sh|js|cjs|mjs|ts|rb)", name):
            return name
    return "inline hook"


def get_argv(handler):
    args = handler.get("args")
    return [handler["command"], *args] if isinstance(args, list) else ["/bin/bash", "-c", handler["command"]]


def run(argv, text, cwd, env, timeout):
    """(exit code, stdout, stderr); on a timeout the hook and everything it started is stopped."""
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stdin.write(text.encode(errors="replace"))
        stdin.seek(0)
        process = subprocess.Popen(
            argv,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        texts = []
        for file in (stdout, stderr):
            file.seek(0)
            texts.append(file.read().decode(errors="replace").strip())
        return code, *texts


def start_async(argv, text, cwd, env, timeout):
    """Hand a hook to a process of its own that keeps its time; nobody waits, and its answer goes nowhere."""
    job = dict(argv=argv, text=text, cwd=cwd, timeout=timeout)
    with tempfile.TemporaryFile() as stdin:
        stdin.write(json.dumps(job).encode())
        stdin.seek(0)
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve())],
            stdin=stdin,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )


def call_hook(client, event_name, handler, payload, env, time_left):
    """One of: {"deny"}, {"ask"}, {"stop"}, {"context"}, {"updatedInput"}, for a `handler` of `client`."""
    name = get_hook_name(" ".join(get_argv(handler)))
    must_block = handler.get("onFailure") == "block" and event_name not in NEVER_BLOCKED

    def get_failure(text):
        message = f"{client} hook {name} {text}"
        return {"deny": message + ", and it must block then."} if must_block else {"context": message + "."}

    default = 30 if client == "Claude" and event_name == "UserPromptSubmit" else DEFAULT_TIMEOUT
    timeout = min(handler.get("timeout", default), time_left)
    job = (get_argv(handler), json.dumps(payload), payload.get("cwd") or None, env)
    if timeout <= 0:
        return get_failure("did not run: no time left")
    try:
        if handler.get("async") and event_name != "SessionEnd":
            start_async(*job, timeout)
            return {}
        code, stdout, stderr = run(*job, timeout)
    except Exception as error:
        return get_failure(f"did not finish: {type(error).__name__}")
    if code == 2:
        return {"deny": stderr or stdout or f"{client} hook {name} refused."}
    if code != 0:
        return get_failure(f"exited with code {code}")
    try:
        output = json.loads(stdout or "{}")
    except ValueError:
        return get_failure("answered with broken JSON") if stdout.startswith("{") else {"context": stdout}
    if not isinstance(output, dict):
        return {"context": stdout}
    return read_answer(client, event_name, name, output)


def read_answer(client, event_name, name, output):
    specific = output.get("hookSpecificOutput")
    specific = specific if isinstance(specific, dict) else {}
    reason = specific.get("permissionDecisionReason") or output.get("reason") or f"{client} hook {name} refused."
    decision = specific.get("permissionDecision")
    context = specific.get("additionalContext", "")
    if output.get("continue") is False and event_name not in NEVER_BLOCKED:
        text = output.get("stopReason") or f"{client} hook {name} stopped the session."
        return {"deny" if event_name in REFUSED_BY_STOP else "stop": text, "context": context}
    if decision == "deny" or output.get("decision") == "block":
        return {"deny": reason}
    if decision in ("ask", "defer"):
        return {"ask": reason, "context": context}
    return {"context": context, "updatedInput": specific.get("updatedInput")}


def call_all(client, event_name, jobs):
    """The answers to `jobs`, (handler, payload, env) each, in their order; the jobs run at the same time."""
    deadline = time.monotonic() + get_time_limit(event_name)

    def call(job):
        handler, payload, env = job
        return call_hook(
            client,
            event_name,
            handler,
            payload,
            env,
            deadline - time.monotonic(),
        )

    with ThreadPoolExecutor(MAX_AT_ONCE) as pool:
        return list(pool.map(call, jobs))


def main():
    job = json.load(sys.stdin)
    run(
        job["argv"],
        job["text"],
        job["cwd"],
        None,
        job["timeout"],
    )


if __name__ == "__main__":
    main()
