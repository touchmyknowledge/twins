"""Carry the limits Claude Code puts on an MCP server; a limit Codex cannot express stops the server."""

import fnmatch
import re

PROMPT = "prompt"
LIMIT_KEYS = ("enabled", "enabled_tools", "disabled_tools", "default_tools_approval_mode")


def get_list(settings, key):
    value = settings.get(key)
    return value if isinstance(value, list) else []


def get_tool_pattern(rule, name):
    """What `rule` says about the server `name`: "*" for all of it, a tool or a pattern, None for nothing."""
    if not isinstance(rule, str):
        return None
    prefix = "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", name)
    if rule == prefix:
        return "*"
    if rule.startswith(prefix + "__"):
        return rule[len(prefix) + 2:]
    if "*" in rule and "(" not in rule and fnmatch.fnmatchcase(prefix + "__tool", rule):
        return "*"
    return None


def find_patterns(permissions, kind, name):
    found = [get_tool_pattern(rule, name) for rule in get_list(permissions, kind)]
    return sorted({pattern for pattern in found if pattern is not None})


def matches_entry(entry, name, server):
    """An item of `deniedMcpServers` or `allowedMcpServers` against one server."""
    if "serverName" in entry:
        return entry["serverName"] == name
    if "serverCommand" in entry:
        return entry["serverCommand"] == [server.get("command"), *server.get("args", [])]
    return isinstance(server.get("url"), str) and fnmatch.fnmatchcase(server["url"], str(entry.get("serverUrl")))


def is_listed(settings, key, name, server):
    entries = [entry for entry in get_list(settings, key) if isinstance(entry, dict)]
    return any(matches_entry(entry, name, server) for entry in entries)


def find_refusal(settings, name, server):
    """Why this server must not reach Codex, or None."""
    if is_listed(
        settings,
        "deniedMcpServers",
        name,
        server,
    ):
        return "deniedMcpServers of Claude blocks it"
    if "allowedMcpServers" in settings and not is_listed(
        settings,
        "allowedMcpServers",
        name,
        server,
    ):
        return "it is not in allowedMcpServers of Claude"
    denied = find_patterns(settings.get("permissions", {}), "deny", name)
    if "*" in denied:
        return "a deny rule of Claude blocks it"
    if any(re.search(r"[*(]", pattern) for pattern in denied):
        return "Codex cannot express a deny rule of Claude for a part of its tools"
    return None


def get_limits(settings, name, current):
    """The limits of the server in Codex: those the user set there and those the rules of Claude ask for."""
    permissions = settings.get("permissions", {})
    limits = {key: current[key] for key in LIMIT_KEYS if key in current}
    denied = set(find_patterns(permissions, "deny", name))
    if not denied <= set(limits.get("disabled_tools", [])):
        limits["disabled_tools"] = sorted(denied | set(limits.get("disabled_tools", [])))
    if find_patterns(permissions, "ask", name):
        limits["default_tools_approval_mode"] = PROMPT
    return limits


def find_projects_without(projects, name):
    """The projects for which the user disabled this server in Claude."""
    return sorted(
        path for path, values in projects.items()
        if isinstance(values, dict) and name in get_list(values, "disabledMcpServers")
    )
