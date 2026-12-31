#!/usr/bin/env python3
"""Run the user's native Codex hooks for Claude Code hook events (installed by Twins)."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib

SKIP = ("/twins/bridge.py", "/twins/reverse_bridge.py", "/claude-compat/")
CONTEXT_EVENTS = {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"}
BLOCK_EVENTS = {"UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop"}
DEFAULT_TIMEOUT = 600


def get_time_limit(event_name):
    """The time for all hooks of one event: a little less than the client gives this bridge (twins/hooks.py)."""
    return 2 if event_name == "SessionEnd" else 610


def codex_home(home):
    return Path(os.environ.get("CODEX_HOME") or home / ".codex")


def ancestors(cwd):
    current = Path(cwd).resolve()
    found = []
    while True:
        found.append(current)
        if (current / ".git").exists() or current.parent == current:
            return found
        current = current.parent


def trusted_folders(home, cwd):
    """Project hooks run only where Codex itself trusts the project, as Codex would."""
    config = codex_home(home) / "config.toml"
    if not config.is_file():
        return []
    projects = tomllib.loads(config.read_text()).get("projects", {})
    folders = ancestors(cwd)
    if not any(projects.get(str(folder), {}).get("trust_level") == "trusted" for folder in folders):
        return []
    return folders


def hook_files(home, cwd):
    files = [codex_home(home) / "hooks.json"]
    files += [folder / ".codex/hooks.json" for folder in reversed(trusted_folders(home, cwd))]
    return [path for path in dict.fromkeys(p.resolve() for p in files) if path.is_file()]


def patch_text(tool, inp):
    path = inp.get("file_path", "")
    if tool == "Write":
        lines = [f"*** Add File: {path}"] + ["+" + line for line in inp.get("content", "").splitlines()]
    else:
        edits = inp.get("edits") or [inp]
        lines = [f"*** Update File: {path}"]
        for edit in edits:
            lines.append("@@")
            lines += ["-" + line for line in edit.get("old_string", "").splitlines()]
            lines += ["+" + line for line in edit.get("new_string", "").splitlines()]
    return "\n".join(["*** Begin Patch"] + lines + ["*** End Patch"]) + "\n"


def codex_payload(event):
    """Give Codex hooks the tool names and inputs they expect from Codex."""
    payload = dict(event)
    tool = event.get("tool_name", "")
    inp = event.get("tool_input") or {}
    if tool in ("Write", "Edit", "MultiEdit"):
        payload["tool_name"] = "apply_patch"
        payload["tool_input"] = {"command": patch_text(tool, inp)}
    elif tool == "AskUserQuestion":
        payload["tool_name"] = "request_user_input"
    return payload


def load_json(path, problems):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        problems.append(f"Twins skipped {path}: it is not a readable JSON object.")
        return {}
    return data


def matches(matcher, tool, problems):
    if matcher in ("", "*"):
        return True
    try:
        return re.search(matcher, tool) is not None
    except re.error:
        problems.append(f"Twins skipped a Codex hook group with an invalid matcher: {matcher!r}.")
        return False


def handlers(home, cwd, event_name, payload, problems):
    for path in hook_files(home, cwd):
        for group in load_json(path, problems).get("hooks", {}).get(event_name, []):
            if event_name in ("PreToolUse", "PostToolUse") and not matches(
                    group.get("matcher", ""), payload.get("tool_name", ""), problems):
                continue
            for handler in group.get("hooks", []):
                command = handler.get("command", "")
                if handler.get("type", "command") != "command" or any(part in command for part in SKIP):
                    continue  # A bridge must never call a bridge.
                yield handler


def get_hook_name(command):
    """The script of a hook; the command itself can hold a secret and does not go into a message."""
    for word in re.split(r"[\s'\"`;&|()<>]+", command):
        name = word.rpartition("/")[2]
        if "=" not in word and "://" not in word and re.fullmatch(r"[A-Za-z0-9_.-]+\.(py|sh|js|cjs|mjs|ts|rb)", name):
            return name
    return "inline hook"


def start_async(command, payload, env=None):
    """Start a hook nobody waits for; it cannot refuse anything."""
    process = subprocess.Popen(
        ["/bin/bash", "-c", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=payload.get("cwd") or None,
        env=env,
        start_new_session=True,
    )
    with contextlib.suppress(BrokenPipeError), process.stdin as stdin:
        stdin.write(json.dumps(payload))
    return {}


def get_failure(name, text, must_block):
    return {"deny": f"Codex hook {text}: {name}; it must block then"} if must_block else {
        "context": f"Codex hook {text}: {name}"}


def call_hook(handler, payload, time_left):
    command, must_block = handler["command"], handler.get("onFailure") == "block"
    name = get_hook_name(command)
    if handler.get("async"):
        return start_async(command, payload)
    try:
        result = subprocess.run(["/bin/bash", "-c", command], input=json.dumps(payload),
            cwd=payload.get("cwd") or None, capture_output=True, text=True,
            timeout=max(0.1, min(handler.get("timeout", DEFAULT_TIMEOUT), time_left())))
    except (OSError, subprocess.TimeoutExpired) as error:
        return get_failure(name, f"did not finish ({type(error).__name__})", must_block)
    if result.returncode == 2:
        return {"deny": result.stderr.strip() or result.stdout.strip() or f"Codex hook refused: {name}"}
    if result.returncode != 0:
        return get_failure(name, f"exited with code {result.returncode}", must_block)
    try:
        output = json.loads(result.stdout or "{}")
    except ValueError:
        return {"context": result.stdout.strip()}
    if not isinstance(output, dict):
        return {"context": result.stdout.strip()}
    specific = output.get("hookSpecificOutput") or {}
    if not isinstance(specific, dict):
        specific = {}
    reason = specific.get("permissionDecisionReason") or output.get("reason") or f"Codex hook refused: {name}"
    if specific.get("permissionDecision") == "deny" or output.get("decision") == "block":
        return {"deny": reason}
    if specific.get("permissionDecision") == "ask":
        return {"ask": reason, "context": specific.get("additionalContext", "")}
    return {"context": specific.get("additionalContext", "")}


def verdict(event_name, contexts, denials, asks):
    if denials and event_name == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": event_name, "permissionDecision": "deny",
                                      "permissionDecisionReason": "\n\n".join(denials)}}
    if denials and event_name in BLOCK_EVENTS:
        return {"decision": "block", "reason": "\n\n".join(denials)}
    contexts = list(dict.fromkeys(filter(None, contexts + denials)))
    specific = {"hookEventName": event_name}
    if asks and event_name == "PreToolUse":
        specific.update(permissionDecision="ask", permissionDecisionReason="\n\n".join(asks))
    if contexts and event_name in CONTEXT_EVENTS:
        specific["additionalContext"] = "\n\n".join(contexts)
    return {"hookSpecificOutput": specific} if len(specific) > 1 else {}


def dispatch(home, event_name, event):
    payload = codex_payload(event) if event_name in ("PreToolUse", "PostToolUse") else dict(event)
    contexts, denials, asks = [], [], []
    jobs = list(handlers(home, event.get("cwd", os.getcwd()), event_name, payload, contexts))
    deadline = time.monotonic() + get_time_limit(event_name)
    with ThreadPoolExecutor(max(1, len(jobs))) as pool:
        results = list(pool.map(lambda handler: call_hook(handler, payload, lambda: deadline - time.monotonic()), jobs))
    for result in results:
        contexts.append(result.get("context", ""))
        if result.get("ask"):
            asks.append(result["ask"])
        if result.get("deny"):
            denials.append(result["deny"])
    return verdict(event_name, contexts, denials, asks)


def main():
    event_name = sys.argv[1]
    event = json.load(sys.stdin)
    result = dispatch(Path.home(), event_name, event)
    if result:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
