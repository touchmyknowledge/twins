#!/usr/bin/env python3
"""Run the user's Claude Code hooks for native Codex hook events (installed by Twins)."""

import contextlib
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys

from hook_runner import call_all, is_runnable
from shared import BYTES_PER_TOKEN, SESSION_START_TOKENS, memory_folders, plugin_root, trusted_project

HERE = Path(__file__).resolve().parent
NOTED = "noted reads"
FILE_ERRORS = (OSError, ValueError, RuntimeError)
BLOCK_EVENTS = {"UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop"}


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
    seen = set()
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
                if not is_runnable(handler):
                    continue
                key = json.dumps([handler, str(plugin)], sort_keys=True)
                if key not in seen:
                    seen.add(key)
                    yield handler, plugin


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
        path = Path(event.get("cwd", os.getcwd())) / os.path.expandvars(os.path.expanduser(word))
        if path.name == "SKILL.md" and path.is_file():
            match = re.search(r"^name:\s*([^\n]+)", path.read_text(errors="replace"), re.M)
            if match:
                skills.append(match.group(1).strip().strip('"\''))
    return skills


def create_env(event, plugin):
    env = dict(os.environ, CLAUDE_PROJECT_DIR=event.get("cwd", os.getcwd()))
    if plugin is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin)
    return env


def translated_events(event, event_name, noted_skills=()):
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
        for name in dict.fromkeys([*read_skills(event), *noted_skills]):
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
        data = json.load(handle)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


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


def find_rule_reads(home, event):
    """The rules that a `cat` command reads, each with the hash of its text."""
    inp = event.get("tool_input", {})
    try:
        words = shlex.split(inp.get("command", ""))
    except ValueError:
        return {}
    if not words or Path(words[0]).name != "cat":
        return {}
    cwd = event.get("cwd", os.getcwd())
    eligible = {path.resolve() for directory in rule_directories(home, cwd) for path in directory.glob("*.md")}
    read = {}
    for word in words[1:]:
        path = (Path(cwd) / Path(os.path.expandvars(os.path.expanduser(word)))).resolve()
        if path in eligible and path.is_file():
            read[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return read


def change_state(home, event, change):
    state = state_file(home, event)
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        data = read_state(handle)
        result = change(data)
        handle.seek(0)
        handle.truncate()
        json.dump(data, handle)
    return result


def note_reads_before_a_rewrite(home, event):
    """Keep what the original command reads: after the call Codex can show only the command of the hook.

    The command itself stays out of the state file, because it can hold a secret.
    """
    with contextlib.suppress(*FILE_ERRORS):
        rules, skills = find_rule_reads(home, event), read_skills(event)
        if (rules or skills) and event.get("tool_use_id"):
            noted = {"rules": rules, "skills": skills}
            change_state(home, event, lambda data: data.setdefault(NOTED, {}).update({event["tool_use_id"]: noted}))


def take_noted_reads(home, event):
    nothing = {"rules": {}, "skills": []}
    state = state_file(home, event)
    if not state.exists():
        return nothing
    with state.open() as handle:
        if event.get("tool_use_id") not in read_state(handle).get(NOTED, {}):
            return nothing
    return change_state(home, event, lambda data: data.get(NOTED, {}).pop(event.get("tool_use_id"), nothing))


def record_rule_reads(home, event, noted):
    response = event.get("tool_response")
    if isinstance(response, dict) and response.get("exit_code", 0) != 0:
        return
    read = {**noted, **find_rule_reads(home, event)}
    if read:
        change_state(home, event, lambda data: data.update(read))


def get_size(texts):
    return sum(len(text.encode()) + 2 for text in texts)


def read_start_texts(home, event):
    """The rules by path and the other texts of Twins; the rules read before this start no longer count as read."""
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
    rules = {str(path): f"Claude rules from {path}:\n{path.read_text()}" for path in rule_paths(home, cwd)}
    return rules, fixed


def pack_start_texts(rules, fixed, hook_texts):
    """Pack whole rules while they fit into the limit beside the texts of the hooks; list the rest by path."""
    overflow_header = "Read these Claude rules in full:\n"
    total = get_size([*fixed, *hook_texts, overflow_header, *rules])
    packed, overflow = [], []
    for path, text in rules.items():
        with_rule = total + get_size([text]) - get_size([path])
        if with_rule <= SESSION_START_TOKENS * BYTES_PER_TOKEN:
            packed.append(text)
            total = with_rule
        else:
            overflow.append(path)
    if overflow:
        packed.append(overflow_header + "\n".join(overflow))
    return packed + fixed


def dispatch(home, event_name, event):
    native = dict(event)
    event = dict(event, session_id="codex-" + safe_id(event.get("session_id")), hook_event_name=event_name)
    contexts, denials = [], []
    if event_name == "SessionStart":
        rules, fixed = read_start_texts(home, native)
    if event_name == "PreToolUse" and event.get("tool_name") == "apply_patch":
        missing = rule_context(home, native)
        if missing:
            return {"hookSpecificOutput": {"hookEventName": event_name, "permissionDecision": "deny",
                "permissionDecisionReason": missing + "\nThen repeat the patch. Read the rules with cat."}}
    noted = {"skills": []}
    if event_name == "PostToolUse" and event.get("tool_name") == "Bash":
        # The hooks of the user run also when the state file cannot be used.
        with contextlib.suppress(*FILE_ERRORS):
            noted = take_noted_reads(home, native)
            record_rule_reads(home, native, noted["rules"])
    variants = translated_events(event, event_name, noted["skills"]) if event_name in ("PreToolUse", "PostToolUse") else [event]
    problems = []
    jobs = [
        (handler, payload, create_env(event, plugin))
        for payload in variants
        for handler, plugin in handlers(home, event.get("cwd", os.getcwd()), event_name, payload, problems)
    ]
    results = call_all("Claude", event_name, jobs)
    contexts.extend(problems)
    updated, stops = None, []
    for result in results:
        contexts.append(result.get("context"))
        stops += [result["stop"]] if result.get("stop") else []
        # Codex has no `ask` or `defer`; passing it through silently would bypass the guard.
        denials += [result[key] for key in ("deny", "ask") if result.get(key)]
        updated = result.get("updatedInput") or updated
    if event_name == "SessionStart":
        hook_texts = dict.fromkeys(filter(None, [*contexts, *denials]))
        contexts = pack_start_texts(rules, fixed, hook_texts) + contexts
    reason = "\n\n".join(denials)
    if stops and event_name in ("Stop", "SubagentStop"):
        return {"continue": False, "stopReason": "\n\n".join(stops)}
    if denials and event_name == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": event_name, "permissionDecision": "deny",
                                      "permissionDecisionReason": reason}}
    if denials and event_name in BLOCK_EVENTS:
        return {"decision": "block", "reason": reason}
    if denials and event_name == "PreCompact":
        stops.append(reason)
    elif denials:
        contexts.append(reason)
    contexts = list(dict.fromkeys(filter(None, contexts)))
    specific = {"hookEventName": event_name}
    if contexts:
        specific["additionalContext"] = "\n\n".join(contexts)
    if updated and event_name == "PreToolUse" and event.get("tool_name") == "Bash":
        note_reads_before_a_rewrite(home, native)
        specific.update(permissionDecision="allow", updatedInput=updated)
    answer = {"hookSpecificOutput": specific} if len(specific) > 1 and event_name != "PreCompact" else {}
    return dict(answer, **{"continue": False, "stopReason": "\n\n".join(stops)}) if stops else answer


def main():
    event_name = sys.argv[1]
    event = json.load(sys.stdin)
    result = dispatch(Path.home(), event_name, event)
    if result:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
