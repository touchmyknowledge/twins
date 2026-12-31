#!/usr/bin/env python3
"""Run the user's Claude Code hooks for native Codex hook events (installed by Twins)."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

from shared import memory_folders, plugin_root, trusted_project

HERE = Path(__file__).resolve().parent
SKIP = ("/twins/bridge.py", "/twins/reverse_bridge.py", "/claude-compat/")
SESSION_START_LIMIT = 40000
DEFAULT_TIMEOUT = 600


def get_time_limit(event_name):
    """The time for all hooks of one event: a little less than the client gives this bridge (twins/hooks.py)."""
    return 2 if event_name == "SessionEnd" else 610


def safe_id(value):
    return re.sub(r"[^a-zA-Z0-9_-]", "_", str(value))[:160] or "unknown"


def state_file(home, event):
    return home / ".twins/state" / (safe_id(event.get("session_id")) + ".json")


def file_events(event):
    """Emit each path, including both sides of a move, without applying the patch."""
    raw = event.get("tool_input", {})
    patch = raw if isinstance(raw, str) else raw.get("command", "")
    changes = []
    current = None
    for line in patch.splitlines():
        match = re.match(r"^\*\*\* (Add|Update|Delete) File: (.+)$", line)
        if match:
            kind, path = match.groups()
            current = {"kind": kind, "path": path, "added": [], "removed": []}
            changes.append(current)
        elif current and line.startswith("*** Move to: "):
            current["move"] = line[len("*** Move to: "):]
        elif current and line.startswith("+"):
            current["added"].append(line[1:])
        elif current and line.startswith("-"):
            current["removed"].append(line[1:])
    result = []
    for change in changes:
        for path in dict.fromkeys([change["path"], change.get("move", change["path"])]):
            absolute = str((Path(event.get("cwd", os.getcwd())) / path).resolve())
            data = dict(event)
            data["tool_name"] = "Write" if change["kind"] == "Add" else "Edit"
            data["tool_input"] = {"file_path": absolute,
                "content": "\n".join(change["added"]),
                "new_string": "\n".join(change["added"]),
                "old_string": "\n".join(change["removed"])}
            data["tool_response"] = {"filePath": absolute}
            result.append(data)
    return result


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
    return {"deny": f"Claude hook {name} {text}, and it must block then."} if must_block else {
        "context": f"Claude hook {name} {text}."}


def call_hook(name, event, handler, time_left, plugin=None):
    command, must_block = handler["command"], handler.get("onFailure") == "block"
    env = dict(os.environ, CLAUDE_PROJECT_DIR=event.get("cwd", os.getcwd()))
    if plugin is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin)
    if handler.get("async"):
        return start_async(command, event, env)
    try:
        result = subprocess.run(["/bin/bash", "-c", command], input=json.dumps(event),
            cwd=event.get("cwd") or None, env=env, capture_output=True, text=True,
            timeout=max(0.1, min(handler.get("timeout", DEFAULT_TIMEOUT), time_left())))
    except (OSError, subprocess.TimeoutExpired) as error:
        return get_failure(name, f"did not finish: {type(error).__name__}", must_block)
    if result.returncode == 2:
        return {"deny": result.stderr.strip() or result.stdout.strip() or f"Claude hook {name} refused."}
    if result.returncode != 0:
        return get_failure(name, f"exited with code {result.returncode}", must_block)
    try:
        output = json.loads(result.stdout or "{}")
    except ValueError:
        return {"context": result.stdout.strip()} if result.stdout.strip() else {}
    if not isinstance(output, dict):
        return {"context": result.stdout.strip()}
    specific = output.get("hookSpecificOutput") or {}
    if not isinstance(specific, dict):
        specific = {}
    decision = specific.get("permissionDecision")
    if output.get("continue") is False and event.get("hook_event_name") not in ("Stop", "SubagentStop"):
        return {"deny": output.get("stopReason") or f"Claude hook {name} stopped the session."}
    if decision in ("deny", "ask", "defer") or output.get("decision") == "block":
        # Codex has no `ask` or `defer`; passing it through silently would bypass the guard.
        return {"deny": specific.get("permissionDecisionReason") or output.get("reason")
                or f"Claude hook {name} refused."}
    return {"context": specific.get("additionalContext", ""), "updatedInput": specific.get("updatedInput")}


def ancestors(cwd):
    current = Path(cwd).resolve()
    found = []
    while True:
        found.append(current)
        if (current / ".git").exists() or current.parent == current:
            return found
        current = current.parent


def load_json(path, problems):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        problems.append(f"Twins skipped {path}: it is not a readable JSON object.")
        return None
    return data


def matches(matcher, tool, problems):
    if matcher in ("", "*"):
        return True
    try:
        return re.search(matcher, tool) is not None
    except re.error:
        problems.append(f"Twins skipped a hook group with an invalid matcher: {matcher!r}.")
        return False


def source_settings(home, cwd, problems):
    paths = [home / ".claude/settings.json"]
    if trusted_project(home, cwd):
        for root in reversed(ancestors(cwd)):
            paths.extend([root / ".claude/settings.json", root / ".claude/settings.local.json"])
    for path in dict.fromkeys(p.resolve() for p in paths):
        if path.is_file():
            data = load_json(path, problems)
            if data is not None:
                yield data


def handlers(home, cwd, event_name, payload, problems):
    settings_layers = list(source_settings(home, cwd, problems))
    sources = [(settings, None) for settings in settings_layers]
    enabled = {}
    for settings in settings_layers:
        enabled.update(settings.get("enabledPlugins", {}))
    for identifier, active in enabled.items():
        if not active:
            continue
        try:
            root = plugin_root(home, identifier)
        except (FileNotFoundError, KeyError, ValueError):
            continue
        hooks_file = root / "hooks/hooks.json"
        plugin_hooks = load_json(hooks_file, problems) if hooks_file.is_file() else None
        if plugin_hooks is not None:
            sources.append((plugin_hooks, root))
    for settings, plugin in sources:
        for group in settings.get("hooks", {}).get(event_name, []):
            if event_name in ("PreToolUse", "PostToolUse") and not matches(
                    group.get("matcher", ""), payload.get("tool_name", ""), problems):
                continue
            for handler in group.get("hooks", []):
                command = handler.get("command", "")
                if handler.get("type", "command") != "command" or any(part in command for part in SKIP):
                    continue  # A bridge must never call a bridge.
                yield get_hook_name(command), handler, plugin


def read_skills(event):
    """Record an observed SKILL.md read, rather than inventing a native Skill tool call."""
    inp = event.get("tool_input", {})
    command = inp.get("command", "") if isinstance(inp, dict) else ""
    try:
        words = shlex.split(command)
    except ValueError:
        return []
    if not words or Path(words[0]).name not in ("cat", "sed", "head", "tail"):
        return []
    skills = []
    for word in words[1:]:
        path = Path(os.path.expandvars(os.path.expanduser(word)))
        if path.name == "SKILL.md" and path.is_file():
            match = re.search(r"^name:\s*([^\n]+)", path.read_text(), re.M)
            if match:
                skills.append(match.group(1).strip().strip('"\''))
    return skills


def translated_events(event, event_name):
    tool = event.get("tool_name", "").split(".")[-1]
    if tool == "apply_patch":
        return file_events(event)
    payload = dict(event)
    inp = dict(event.get("tool_input") or {})
    if tool in ("request_user_input", "request_user_input_async"):
        payload["tool_name"] = "AskUserQuestion"
        inp["questions"] = [dict(q, question=q.get("question", q.get("title", "")))
                            for q in inp.get("questions", [])]
    elif tool in ("send_message", "followup_task", "send_input"):
        payload["tool_name"] = "SendMessage"
        inp["to"] = inp.get("to", inp.get("target", inp.get("id")))
    elif tool in ("interrupt_agent", "close_agent"):
        payload["tool_name"] = "TaskStop"
        inp["task_id"] = inp.get("target", inp.get("id"))
    payload["tool_input"] = inp
    result = [payload]
    if event_name == "PostToolUse" and tool == "Bash":
        for name in read_skills(event):
            result.append(dict(event, tool_name="Skill", tool_input={"skill": name}))
    return result


def rule_directories(home, cwd):
    directories = [home / ".claude/rules"]
    if trusted_project(home, cwd):
        directories.extend(root / ".claude/rules" for root in ancestors(cwd))
    return list(dict.fromkeys(path.resolve() for path in directories))


def rule_paths(home, cwd, paths=None):
    found = []
    for directory in rule_directories(home, cwd):
        for source in sorted(directory.glob("*.md")):
            text = source.read_text()
            if not text.startswith("---\n"):
                if paths is None:
                    found.append(source)
                continue
            front = text.split("---", 2)[1]
            patterns = re.findall(r'^\s*-\s*["\'](.*?)["\']\s*$', front, re.M)
            if paths is None:
                if "paths:" not in front:
                    found.append(source)
            elif any(fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch("/" + path, pattern)
                     for path in paths for pattern in patterns):
                found.append(source)
    return list(dict.fromkeys(found))


def read_state(handle):
    handle.seek(0)
    try:
        return json.load(handle)
    except ValueError:
        return {}


def rule_context(home, event):
    paths = [data["tool_input"]["file_path"] for data in file_events(event)]
    if not paths:
        return ""
    rules = rule_paths(home, event.get("cwd", os.getcwd()), paths)
    state = state_file(home, event)
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        seen = read_state(handle)
        needed = [str(source) for source in rules
                  if seen.get(str(source)) != hashlib.sha256(source.read_bytes()).hexdigest()]
    if not needed:
        return ""
    return "Before changing files, read these Claude rules in full:\n" + "\n".join(needed)


def record_rule_reads(home, event):
    inp = event.get("tool_input", {})
    try:
        words = shlex.split(inp.get("command", ""))
    except ValueError:
        return
    if not words or Path(words[0]).name != "cat":
        return
    response = event.get("tool_response")
    if isinstance(response, dict) and response.get("exit_code", 0) != 0:
        return
    cwd = event.get("cwd", os.getcwd())
    eligible = {path.resolve() for directory in rule_directories(home, cwd) for path in directory.glob("*.md")}
    read = {}
    for word in words[1:]:
        path = (Path(cwd) / Path(os.path.expandvars(os.path.expanduser(word)))).resolve()
        if path in eligible and path.is_file():
            read[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not read:
        return
    state = state_file(home, event)
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        data = read_state(handle)
        data.update(read)
        handle.seek(0)
        handle.truncate()
        json.dump(data, handle)


def start_context(home, event):
    """Pack whole rules while they fit the SessionStart context limit; list the rest by path."""
    cwd = event.get("cwd", os.getcwd())
    state = state_file(home, event)
    if state.exists():
        state.write_text("{}")
    fixed = []
    instructions = HERE / "INSTRUCTIONS.md"
    if instructions.is_file():
        fixed.append(instructions.read_text())
    memories = memory_folders(home, cwd)
    if memories:
        fixed.append("Claude project memory shared with Codex: " + "\n".join(map(str, memories))
            + ". Read MEMORY.md there and re-check changeable facts before acting on them.")
    rules = rule_paths(home, cwd)
    overflow_header = "Read these Claude rules in full:\n"
    reserve = len(overflow_header) + sum(len(str(path)) + 1 for path in rules) + 2
    total = sum(len(text) + 2 for text in fixed) + reserve
    packed, overflow = [], []
    for path in rules:
        text = f"Claude rules from {path}:\n{path.read_text()}"
        if total + len(text) + 2 <= SESSION_START_LIMIT:
            packed.append(text)
            total += len(text) + 2
        else:
            overflow.append(str(path))
    if overflow:
        packed.append(overflow_header + "\n".join(overflow))
    return packed + fixed


def dispatch(home, event_name, event):
    native = dict(event)
    event = dict(event, session_id="codex-" + safe_id(event.get("session_id")), hook_event_name=event_name)
    contexts, denials = [], []
    if event_name == "SessionStart":
        contexts.extend(start_context(home, native))
    if event_name == "PreToolUse" and event.get("tool_name") == "apply_patch":
        missing = rule_context(home, native)
        if missing:
            return {"hookSpecificOutput": {"hookEventName": event_name, "permissionDecision": "deny",
                "permissionDecisionReason": missing + "\nThen repeat the patch. Read the rules with cat."}}
    if event_name == "PostToolUse" and event.get("tool_name") == "Bash":
        record_rule_reads(home, native)
    variants = translated_events(event, event_name) if event_name in ("PreToolUse", "PostToolUse") else [event]
    problems, results = [], []
    deadline = time.monotonic() + get_time_limit(event_name)
    for payload in variants:
        jobs = list(handlers(home, event.get("cwd", os.getcwd()), event_name, payload, problems))
        with ThreadPoolExecutor(max(1, len(jobs))) as pool:
            results += pool.map(
                lambda job, payload=payload: call_hook(job[0], payload, job[1], lambda: deadline - time.monotonic(), job[2]),
                jobs,
            )
    contexts.extend(problems)
    updated = None
    for result in results:
        if result.get("context"):
            contexts.append(result["context"])
        if result.get("deny"):
            denials.append(result["deny"])
        if result.get("updatedInput"):
            updated = result["updatedInput"]
    if denials:
        if event_name == "PreToolUse":
            return {"hookSpecificOutput": {"hookEventName": event_name, "permissionDecision": "deny",
                                          "permissionDecisionReason": "\n\n".join(denials)}}
        return {"decision": "block", "reason": "\n\n".join(denials)}
    contexts = list(dict.fromkeys(filter(None, contexts)))
    specific = {"hookEventName": event_name}
    if contexts:
        specific["additionalContext"] = "\n\n".join(contexts)
    if updated and event_name == "PreToolUse" and event.get("tool_name") == "Bash":
        specific.update(permissionDecision="allow", updatedInput=updated)
    return {"hookSpecificOutput": specific} if len(specific) > 1 else {}


def main():
    event_name = sys.argv[1]
    event = json.load(sys.stdin)
    result = dispatch(Path.home(), event_name, event)
    if result:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
