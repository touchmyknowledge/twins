#!/usr/bin/env python3
"""Run the user's native Codex hooks for Claude Code hook events (installed by Twins)."""

import json
import os
from pathlib import Path
import re
import sys
import tomllib

from hook_runner import call_all

SKIP = ("/twins/bridge.py", "/twins/reverse_bridge.py", "/claude-compat/")
CONTEXT_EVENTS = {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"}
BLOCK_EVENTS = {"UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop", "PreCompact"}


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
                if not command or handler.get("type", "command") != "command" or any(part in command for part in SKIP):
                    continue  # A bridge must never call a bridge.
                yield handler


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
    jobs = [
        (handler, payload, None)
        for handler in handlers(home, event.get("cwd", os.getcwd()), event_name, payload, contexts)
    ]
    stops = []
    for result in call_all("Codex", event_name, jobs):
        contexts.append(result.get("context", ""))
        asks += [result["ask"]] if result.get("ask") else []
        denials += [result["deny"]] if result.get("deny") else []
        stops += [result["stop"]] if result.get("stop") else []
    answer = verdict(event_name, contexts, denials, asks)
    return dict(answer, **{"continue": False, "stopReason": "\n\n".join(stops)}) if stops else answer


def main():
    event_name = sys.argv[1]
    event = json.load(sys.stdin)
    result = dispatch(Path.home(), event_name, event)
    if result:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
