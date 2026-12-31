"""Register one bridge handler per hook event, keeping every foreign handler."""

import copy
import shlex
import sys

from twins.plan import load_runtime_shared, read_json

OUTER_TIMEOUT = 620
EVENTS = (
    ("SessionStart", OUTER_TIMEOUT),
    ("PreToolUse", OUTER_TIMEOUT),
    ("PostToolUse", OUTER_TIMEOUT),
    ("UserPromptSubmit", OUTER_TIMEOUT),
    ("SessionEnd", 3),
    ("Stop", OUTER_TIMEOUT),
    ("SubagentStart", OUTER_TIMEOUT),
    ("SubagentStop", OUTER_TIMEOUT),
    ("PreCompact", OUTER_TIMEOUT),
)
CONTEXT_LIMITS = {
    "SessionStart": load_runtime_shared().SESSION_START_TOKENS,
    "PreToolUse": 5000,
    "PostToolUse": 5000,
    "UserPromptSubmit": 5000,
    "SubagentStart": 5000,
}


def without_script(groups, script):
    kept = []
    for group in groups:
        handlers = [h for h in group.get("hooks", []) if str(script) not in h.get("command", "")]
        if handlers:
            kept.append(dict(group, hooks=handlers))
    return kept


def with_bridge(settings, script, context_limits):
    """Return a copy of `settings` whose hooks hold exactly one handler per event for `script`."""
    result = copy.deepcopy(settings)
    hooks = result.setdefault("hooks", {})
    prefix = shlex.join([sys.executable, str(script)])
    for event, timeout in EVENTS:
        groups = without_script(hooks.get(event, []), script)
        handler = {"type": "command", "command": prefix + " " + event, "timeout": timeout}
        if context_limits and event in CONTEXT_LIMITS:
            handler["additionalContextLimit"] = CONTEXT_LIMITS[event]
        groups.append({"hooks": [handler]})
        hooks[event] = groups
    return result


def find_commands(settings):
    return [
        handler.get("command", "")
        for groups in settings.get("hooks", {}).values()
        for group in groups
        for handler in group.get("hooks", [])
    ]


def foreign_commands(settings, is_bridge):
    return [command for command in find_commands(settings) if not is_bridge(command)]


def report_hook_files(plan, paths, is_bridge):
    for path in paths:
        try:
            report_unsupported(plan, path, read_json(path, {}), is_bridge)
        except (ValueError, AttributeError, TypeError) as error:
            plan.skip(path, f"hooks not read ({type(error).__name__})")


def report_unsupported(plan, path, settings, is_bridge):
    """Name the handlers a bridge does not run as their own client does; their text can hold a secret and stays out."""
    events = {event for event, _ in EVENTS}
    for event, groups in settings.get("hooks", {}).items():
        for handler in (handler for group in groups for handler in group.get("hooks", [])):
            kind = handler.get("type", "command")
            if is_bridge(handler.get("command") or ""):
                continue
            if event not in events:
                plan.skip(f"{path} hooks.{event}", "the bridge has no such event; the hook does not run")
            elif kind != "command":
                plan.skip(f"{path} hooks.{event}: {kind} handler", "the bridge runs commands only; the hook does not run")
            elif "if" in handler:
                plan.skip(f"{path} hooks.{event}: if", "the bridge ignores the condition; the hook runs every time")
            if kind == "command" and event in events and handler.get("async"):
                plan.skip(f"{path} hooks.{event}: async", "the hook runs, but its answer does not reach the agent")
