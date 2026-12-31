"""Take what Twins added out of a file that the user changed after the apply."""

import json
import re
import shlex
import tomllib

from twins import mcp
from twins.hooks import find_commands
from twins.plan import FALLBACK, TWINS_BRIDGES, get_json_text, is_twins_bridge

EMPTY = "{}"
HOOK_FILES = ("hooks.json", "settings.json")
SERVER_FILES = ("config.toml", ".claude.json")


def has_bridge(settings):
    return any(is_twins_bridge(command) for command in find_commands(settings))


def is_command_of_twins(command):
    """True for a command as Twins writes it: interpreter, bridge, event."""
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return len(words) == 3 and words[1].endswith(TWINS_BRIDGES)


def get_handler_key(event, group, handler):
    conditions = {key: value for key, value in group.items() if key != "hooks"}
    return event, json.dumps(conditions, sort_keys=True), json.dumps(handler, sort_keys=True)


def find_handlers_of_twins(settings):
    return {
        get_handler_key(event, group, handler)
        for event, groups in settings.get("hooks", {}).items()
        for group in groups
        for handler in group.get("hooks", [])
        if is_command_of_twins(handler.get("command", ""))
    }


def create_hooks_without_bridge(original, written, current):
    """Take out the handlers the apply wrote; one the user changed since, in any part, is the user's."""
    before, now = json.loads(original or EMPTY), json.loads(current)
    if has_bridge(before) or not has_bridge(now):
        return current
    handlers = find_handlers_of_twins(json.loads(written))
    hooks = {}
    for event, groups in now["hooks"].items():
        kept = []
        for group in groups:
            own = [handler for handler in group.get("hooks", []) if get_handler_key(event, group, handler) in handlers]
            rest = [handler for handler in group.get("hooks", []) if handler not in own]
            if rest or not own:
                kept.append(dict(group, hooks=rest) if own else group)
        if kept or event in before.get("hooks", {}) or not groups:
            hooks[event] = kept
    now["hooks"] = hooks
    if not hooks and "hooks" not in before:
        del now["hooks"]

    return get_json_text(now)


def get_comparable(server):
    """A server without its tool approvals, which the user gives while it works."""
    if not isinstance(server, dict):
        return server
    tools = {
        tool: {key: value for key, value in values.items() if key != "approval_mode"}
        for tool, values in server.get("tools", {}).items()
    }
    rest = mcp.without_empty_env({key: value for key, value in server.items() if key != "tools"})

    return dict(rest, tools={tool: values for tool, values in tools.items() if values})


def find_changes(original, written, current):
    """(names the apply changed and the user did not touch since, True when the user touched one of them)."""
    changed = [name for name in {**original, **written} if original.get(name) != written.get(name)]
    untouched = [
        name for name in changed
        if get_comparable(current.get(name)) == get_comparable(written.get(name))
    ]
    left = [name for name in changed if name not in untouched and (name in current or name in original)]
    return untouched, bool(left)


def get_settings_text(text, name, with_tools):
    """The settings of one server as they stand in `text`, without comments."""
    items = []
    for path, statements in mcp.find_regions(text):
        if path[:2] == ("mcp_servers", name) and (with_tools or path[2:3] != ("tools",)):
            items += [
                item.rstrip("\n") + "\n" for item in statements
                if not mcp.is_comment_or_blank(item) and (with_tools or not mcp.is_tool_setting(item))
            ]
    return "".join(items)


def find_managed_servers(text):
    servers = tomllib.loads(text).get("mcp_servers", {})
    return {name: servers[name] for name in mcp.managed_names(text)}


def restore_server(text, original, name, is_there):
    """Put the entry from before the apply back, in its place or, when the apply removed it, at the end."""
    if is_there:
        return mcp.create_config_with_server(
            text,
            name,
            get_settings_text(
                original,
                name,
                with_tools=False,
            ),
        )
    table = mcp.get_tag(name) + get_settings_text(
        original,
        name,
        with_tools=True,
    )

    return text.rstrip("\n") + ("\n\n" if text.strip() else "") + table


def create_codex_config_without_twins(original, written, current):
    before = find_managed_servers(original)
    servers = tomllib.loads(current).get("mcp_servers", {})
    untouched, has_leftovers = find_changes(
        before,
        find_managed_servers(written),
        servers,
    )
    text = current
    for name in untouched:
        if name in before:
            text = restore_server(
                text,
                original,
                name,
                name in servers,
            )
        else:
            text = mcp.without_managed(text, name)
    fallback = FALLBACK.rstrip("\n")
    if fallback in written and fallback not in original:
        text = re.sub(re.escape(fallback) + r"\n\n?", "", text, count=1)

    data = tomllib.loads(text)
    if fallback in written and fallback not in original and "CLAUDE.md" in data.get("project_doc_fallback_filenames", []):
        has_leftovers = True

    return text, has_leftovers


def create_state_without_servers(original, written, current):
    before, now = json.loads(original or EMPTY), json.loads(current)
    earlier, servers = before.get("mcpServers", {}), now.get("mcpServers", {})
    untouched, has_leftovers = find_changes(
        earlier,
        json.loads(written).get("mcpServers", {}),
        servers,
    )
    if not untouched:
        return current, has_leftovers
    now["mcpServers"] = {name: server for name, server in servers.items() if name not in untouched}
    if not now["mcpServers"] and "mcpServers" not in before:
        del now["mcpServers"]

    return get_json_text(now), has_leftovers


def create_clean_text(name, original, written, current):
    """(text of the changed settings file `name` without the parts of Twins, True when such a part is still in it).

    `written` is what the apply wrote; None for a backup of an older Twins, which cannot be told from the user's edits.
    """
    if written is None:
        return current, True
    if name in HOOK_FILES:
        text = create_hooks_without_bridge(
            original,
            written,
            current,
        )
        return text, has_bridge(json.loads(text))
    if name in SERVER_FILES:
        create = create_codex_config_without_twins if name == "config.toml" else create_state_without_servers
        return create(
            original,
            written,
            current,
        )

    return current, True
