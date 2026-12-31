"""Register one bridge handler per hook event, keeping every foreign handler."""

import copy
import shlex
import sys

EVENTS = (
    ("SessionStart", 10),
    ("PreToolUse", 620),
    ("PostToolUse", 150),
    ("UserPromptSubmit", 20),
    ("SessionEnd", 3),
    ("Stop", 15),
    ("SubagentStart", 10),
    ("SubagentStop", 10),
    ("PreCompact", 10),
)
CONTEXT_LIMITS = {
    "SessionStart": 40000,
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
