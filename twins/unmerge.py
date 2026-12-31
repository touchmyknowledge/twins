"""Take what Twins added out of a file that the user changed after the apply."""

import hashlib
import json
import re
import shlex
import tomllib

from twins import mcp
from twins.plan import FALLBACK, TWINS_BRIDGES, is_twins_bridge

EMPTY = "{}"


def get_server_digest(server):
    return hashlib.sha256(json.dumps(server, sort_keys=True).encode()).hexdigest()


def find_bridge_commands(settings):
    return [
        handler.get("command", "")
        for groups in settings.get("hooks", {}).values()
        for group in groups
        for handler in group.get("hooks", [])
        if is_twins_bridge(handler.get("command", ""))
    ]


def is_handler_of_twins(handler):
    """True for a command as Twins writes it: interpreter, bridge, event; one the user added to is the user's."""
    try:
        words = shlex.split(handler.get("command", ""))
    except ValueError:
        return False
    return len(words) == 3 and words[1].endswith(TWINS_BRIDGES)


def create_hooks_without_bridge(original, current):
    before, now = json.loads(original or EMPTY), json.loads(current)
    if find_bridge_commands(before) or not find_bridge_commands(now):
        return current
    hooks = {}
    for event, groups in now["hooks"].items():
        kept = []
        for group in groups:
            own = [handler for handler in group.get("hooks", []) if is_handler_of_twins(handler)]
            rest = [handler for handler in group.get("hooks", []) if handler not in own]
            if rest or not own:
                kept.append(dict(group, hooks=rest) if own else group)
        if kept or event in before.get("hooks", {}) or not groups:
            hooks[event] = kept
    now["hooks"] = hooks
    if not hooks and "hooks" not in before:
        del now["hooks"]

    return json.dumps(now, ensure_ascii=False, indent=2) + "\n"


def is_server_unchanged(name, server, added):
    if not isinstance(server, dict):
        return False
    own = {key: value for key, value in server.items() if key != "tools"}
    tools = server.get("tools", {})
    if any(set(values) - {"approval_mode"} for values in tools.values()):
        return False

    return added.get(name) == get_server_digest(mcp.without_empty_env(own))


def get_table_text(text, name):
    """The tables of one server as they stand in `text`, tool approvals excepted."""
    server = ("mcp_servers", name)
    regions = mcp.find_regions(text)
    return "".join("".join(items) for path, items in regions if path[:2] == server and path[2:3] != ("tools",))


def create_codex_config_without_twins(original, current, added):
    servers = tomllib.loads(current).get("mcp_servers", {})
    before = mcp.managed_names(original)
    text = current
    for name in mcp.managed_names(current):
        if name not in added or not is_server_unchanged(name, servers[name], added):
            continue
        if name in before:
            text = mcp.create_config_with_server(
                text,
                name,
                get_table_text(original, name),
            )
        else:
            text = mcp.without_managed(text, name)
    if FALLBACK not in original:
        text = re.sub(re.escape(FALLBACK.rstrip("\n")) + r"\n\n?", "", text, count=1)

    return text


def has_servers_of_twins(original, text, added):
    """True when a server that this apply added or changed is still there as the user left it."""
    before = mcp.managed_names(original)
    servers, earlier = (tomllib.loads(item).get("mcp_servers", {}) for item in (text, original))
    now = mcp.managed_names(text)
    return any(name not in before or (name in added and servers[name] != earlier.get(name)) for name in now)


def create_state_without_servers(original, current, added):
    now = json.loads(current)
    servers = now.get("mcpServers", {})
    kept = {name: server for name, server in servers.items() if not is_server_unchanged(name, server, added)}
    if len(kept) == len(servers):
        return current
    now["mcpServers"] = kept
    if not kept and "mcpServers" not in json.loads(original or EMPTY):
        del now["mcpServers"]

    return json.dumps(now, ensure_ascii=False, indent=2) + "\n"


def create_clean_text(entry, original, current):
    """(text of a changed file without the parts Twins added, True when a part of Twins is still in it)."""
    name = entry["path"].rsplit("/", 1)[-1]
    added = entry.get("servers", {})
    try:
        if name in ("hooks.json", "settings.json"):
            text = create_hooks_without_bridge(original, current)
            return text, bool(find_bridge_commands(json.loads(text)))
        if name == "config.toml":
            text = create_codex_config_without_twins(
                original,
                current,
                added,
            )
            return text, has_servers_of_twins(original, text, added)
        if name == ".claude.json":
            text = create_state_without_servers(
                original,
                current,
                added,
            )
            return text, bool(set(added) & set(json.loads(text).get("mcpServers", {})))
    except (ValueError, AttributeError, TypeError, KeyError):
        return current, True

    return current, True
