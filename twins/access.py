"""Carry the limits Claude Code puts on an MCP server; a limit Codex cannot express stops the server."""

import re

PROMPT = "prompt"
SERVER_KEYS = {"serverName": str, "serverCommand": list, "serverUrl": str}
LIMIT_KEYS = ("enabled", "enabled_tools", "disabled_tools", "default_tools_approval_mode")


def is_server_item(item):
    return any(isinstance(item.get(key), kind) for key, kind in SERVER_KEYS.items())


def get_list(settings, key):
    """A list of limits; anything else stops the run, because an ignored limit widens access."""
    value = settings.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"{key} in the Claude settings is {type(value).__name__}, not a list")
    kind = dict if key.endswith("McpServers") else str
    wrong = [index for index, item in enumerate(value) if not isinstance(item, kind)]
    if wrong:
        raise ValueError(f"{key} in the Claude settings: items {wrong} are not of type {kind.__name__}")
    wrong = [index for index, item in enumerate(value) if kind is dict and not is_server_item(item)]
    if wrong:
        raise ValueError(f"{key} in the Claude settings: items {wrong} have no valid {', '.join(SERVER_KEYS)}")
    return value


def get_permissions(settings):
    value = settings.get("permissions", {})
    if not isinstance(value, dict):
        raise ValueError(f"permissions in the Claude settings is {type(value).__name__}, not an object")
    return value


def matches_glob(text, pattern):
    """Only `*` is special, as in the rules of Claude."""
    return re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), text, re.S) is not None


def get_rule_prefix(name):
    return "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", name)


def get_tool_pattern(rule, name):
    """What `rule` says about the server `name`: "*" for all of it, a tool or a pattern, None for nothing."""
    server = get_rule_prefix(name)
    if matches_glob(server, rule):
        return "*"
    for end in range(len(rule), 0, -1):
        if rule[:end].endswith("__") and matches_glob(server + "__", rule[:end]):
            return rule[end:]
    return "*" if "(" not in rule and matches_glob(server + "__", rule) else None


def find_patterns(permissions, kind, name):
    found = [get_tool_pattern(rule, name) for rule in get_list(permissions, kind)]
    return sorted({pattern for pattern in found if pattern is not None})


def matches_url(url, pattern):
    """The host is compared without case; a pattern without a path covers every path of the host."""
    parts = re.compile(r"((?:[^/]*//)?[^/]*)(.*)", re.S)
    host, path = parts.fullmatch(url).groups()
    wanted_host, wanted_path = parts.fullmatch(pattern).groups()
    return matches_glob(host.lower(), wanted_host.lower()) and (not wanted_path or matches_glob(path, wanted_path))


def matches_entry(entry, name, server):
    """An item of `deniedMcpServers` or `allowedMcpServers` against one server."""
    if "serverName" in entry:
        return entry["serverName"] == name
    if "serverCommand" in entry:
        args = server.get("args")
        return entry["serverCommand"] == [server.get("command"), *(args if isinstance(args, list) else [])]
    return isinstance(server.get("url"), str) and matches_url(server["url"], entry["serverUrl"])


def is_allowed(settings, name, server):
    """Claude goes by the command or the address, not by the name, once the allowlist has such an item."""
    if "allowedMcpServers" not in settings:
        return True
    entries = get_list(settings, "allowedMcpServers")
    kind = "serverCommand" if "command" in server else "serverUrl"
    entries = [entry for entry in entries if kind in entry] or [entry for entry in entries if "serverName" in entry]
    return any(matches_entry(entry, name, server) for entry in entries)


def find_refusal(settings, name, server):
    """Why this server must not reach Codex, or None."""
    if any(matches_entry(entry, name, server) for entry in get_list(settings, "deniedMcpServers")):
        return "deniedMcpServers of Claude blocks it"
    if not is_allowed(settings, name, server):
        return "it is not in allowedMcpServers of Claude"
    denied = find_patterns(get_permissions(settings), "deny", name)
    if "*" in denied:
        return "a deny rule of Claude blocks it"
    if any(re.search(r"[*(]", pattern) for pattern in denied):
        return "Codex cannot express a deny rule of Claude for a part of its tools"
    return None


def get_limits(settings, name, current):
    """The limits of the server in Codex: those the user set there and those the rules of Claude ask for."""
    permissions = get_permissions(settings)
    limits = {key: current[key] for key in LIMIT_KEYS if key in current}
    denied = set(find_patterns(permissions, "deny", name))
    if not denied <= set(limits.get("disabled_tools", [])):
        limits["disabled_tools"] = sorted(denied | set(limits.get("disabled_tools", [])))
    if find_patterns(permissions, "ask", name):
        limits["default_tools_approval_mode"] = PROMPT
    return limits


def is_allowed_as_a_whole(settings, name):
    """Claude takes a pattern in an allow rule only after the literal name of the server."""
    server = get_rule_prefix(name)
    return any(rule in (server, server + "__*") for rule in get_list(get_permissions(settings), "allow"))


def get_limits_to_write(settings, name, current):
    """As `get_limits`; a tool without a rule asks in Claude, so it asks in Codex unless Claude allows the whole server."""
    limits = get_limits(settings, name, current)
    if not is_allowed_as_a_whole(settings, name):
        limits.setdefault("default_tools_approval_mode", PROMPT)
    return limits


def find_projects_without(projects, name):
    """The projects for which the user disabled this server in Claude."""
    return sorted(
        path for path, values in projects.items()
        if isinstance(values, dict) and name in (values.get("disabledMcpServers") or [])
    )


def find_approved_tools(settings, name, current):
    """The tools the user approved in Codex although a rule of Claude asks about the server."""
    if not find_patterns(get_permissions(settings), "ask", name):
        return []
    tools = current.get("tools", {})
    return sorted(tool for tool, values in tools.items() if isinstance(values, dict) and values.get("approval_mode") == "approve")


def get_ordered(value):
    return sorted(value) if isinstance(value, list) else value


def find_extra_limits(settings, name, current):
    """The limits in Codex that no rule of Claude asks for: the user set them, or a rule is gone since."""
    asked = get_limits_to_write(settings, name, {})
    return sorted(key for key in LIMIT_KEYS if key in current and get_ordered(current[key]) != asked.get(key))
