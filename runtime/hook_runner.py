"""Run the hooks of one event the way both clients do; shared by the two bridges of Twins."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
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
REFUSED_BY_STOP = ("PreToolUse", "UserPromptSubmit")
DECISIONS = (None, "allow", "deny", "ask", "defer")
BRIDGES = ("/twins/bridge.py", "/twins/reverse_bridge.py", "/claude-compat/")
running = set()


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


def is_runnable(handler):
    """A command that is not a bridge of Twins itself: a bridge must never call a bridge."""
    args = handler.get("args")
    words = [handler.get("command"), *(args if isinstance(args, list) else [])]
    is_bridge = any(part in str(word) for word in words for part in BRIDGES)
    return handler.get("type", "command") == "command" and bool(handler.get("command")) and not is_bridge


def get_argv(handler, env):
    """A shell gets the command as it is; with `args` there is no shell, so the paths of Claude are filled here."""
    args = handler.get("args")
    if not isinstance(args, list):
        return ["/bin/bash", "-c", handler["command"]]
    argv = [handler["command"], *args]
    for name in ("CLAUDE_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR"):
        if env and name in env:
            argv = [word.replace(f"${{{name}}}", env[name]) for word in argv]
    return argv


def stop_group(pid):
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGKILL)


def stop_all(number, _):
    """The client stopped the bridge: its hooks must not go on without it."""
    for pid in list(running):
        stop_group(pid)
    os._exit(128 + number)


def wait_for_writers(pid):
    """A child can still write the answer after the hook itself has ended, for example `tee`."""
    deadline = time.monotonic() + 1
    with contextlib.suppress(OSError):
        while time.monotonic() < deadline:
            os.killpg(pid, 0)
            time.sleep(0.01)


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
        running.add(process.pid)
        try:
            code = process.wait(timeout)
            wait_for_writers(process.pid)
        except subprocess.TimeoutExpired:
            stop_group(process.pid)
            process.wait()
            raise
        finally:
            running.discard(process.pid)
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


def get_handler_name(handler):
    args = handler.get("args")
    return get_hook_name(" ".join(map(str, [handler.get("command"), *(args if isinstance(args, list) else [])])))


def get_failure(client, event_name, handler, text):
    message = f"{client} hook {get_handler_name(handler)} {text}"
    if handler.get("onFailure") == "block" and event_name not in NEVER_BLOCKED:
        return {"deny": message + ", and it must block then."}
    return {"context": message + "."}


def call_hook(client, event_name, handler, payload, env, time_left):
    """One of: {"deny"}, {"ask"}, {"stop"}, {"context"}, {"updatedInput"}, for a `handler` of `client`."""
    default = 30 if client == "Claude" and event_name == "UserPromptSubmit" else DEFAULT_TIMEOUT
    timeout = handler.get("timeout") or default
    job = (get_argv(handler, env), json.dumps(payload), payload.get("cwd") or None, env)
    if handler.get("async") and event_name != "SessionEnd":
        start_async(*job, handler.get("timeout") or DEFAULT_TIMEOUT)
        return {}
    if time_left <= 0:
        return get_failure(client, event_name, handler, "did not run: no time left")
    code, stdout, stderr = run(*job, min(timeout, time_left))
    if code == 2:
        return {"deny": stderr or stdout or f"{client} hook {get_handler_name(handler)} refused."}
    if code != 0:
        return get_failure(client, event_name, handler, f"exited with code {code}")
    try:
        output = json.loads(stdout or "{}")
    except ValueError:
        if stdout.startswith("{"):
            return get_failure(client, event_name, handler, "answered with broken JSON")
        return {"context": stdout}
    if not isinstance(output, dict):
        return {"context": stdout}
    answer = read_answer(event_name, f"{client} hook {get_handler_name(handler)}", output)
    return answer or get_failure(client, event_name, handler, "gave an answer that is not valid")


def read_answer(event_name, name, output):
    """The answer of a hook, or None when its decision is not one the clients know."""
    specific = output.get("hookSpecificOutput") or {}
    if not isinstance(specific, dict) or specific.get("permissionDecision") not in DECISIONS:
        return None
    if output.get("decision") not in (None, "block", "approve"):
        return None
    reason = str(specific.get("permissionDecisionReason") or output.get("reason") or f"{name} refused.")
    decision = specific.get("permissionDecision")
    context = str(specific.get("additionalContext") or "")
    if output.get("continue") is False and event_name != "SessionEnd":
        text = str(output.get("stopReason") or f"{name} stopped the session.")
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
        try:
            return call_hook(
                client,
                event_name,
                handler,
                payload,
                env,
                deadline - time.monotonic(),
            )
        except Exception as error:
            return get_failure(client, event_name, handler, f"did not finish: {type(error).__name__}")

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, stop_all)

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
