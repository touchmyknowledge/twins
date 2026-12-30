"""Convert MCP server entries between Claude JSON and Codex TOML."""

import json
import re
import tomllib

COMMON = {"command", "args", "env", "url"}
TAG = "# twins-managed mcp_servers "


def claude_to_codex(server):
    """Return (codex entry or None, keys that were not migrated)."""
    if not isinstance(server, dict):
        return None, [f"{type(server).__name__} instead of an object"]
    kind = server.get("type", "stdio" if "command" in server else "http")
    unknown = sorted(set(server) - COMMON - {"type"})
    if kind == "stdio" and isinstance(server.get("command"), str):
        entry = {"command": server["command"]}
    elif kind in ("http", "sse") and isinstance(server.get("url"), str):
        entry = {"url": server["url"]}
        if kind == "sse":
            unknown.append("type sse (written as a plain url)")
    else:
        return None, [f"type {kind} without a usable command or url"]
    for key in ("args", "env"):
        if key in server and kind == "stdio":
            entry[key] = server[key]
    return without_empty_env(entry), unknown


def without_empty_env(entry):
    return {key: value for key, value in entry.items() if not (key == "env" and value == {})}


def codex_to_claude(server):
    if server.get("enabled") is False:
        return None, ["disabled in Codex, not migrated"]
    unknown = sorted(set(server) - COMMON - {"tools", "enabled"})
    if isinstance(server.get("command"), str):
        entry = {"type": "stdio", "command": server["command"]}
        entry.update({key: server[key] for key in ("args", "env") if key in server})
        return without_empty_env(entry), unknown
    if isinstance(server.get("url"), str):
        return {"type": "http", "url": server["url"]}, unknown
    return None, ["no command or url"]


def approval_modes(server):
    return {
        tool: values["approval_mode"]
        for tool, values in server.get("tools", {}).items()
        if isinstance(values, dict) and "approval_mode" in values
    }


def toml_key(name):
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def toml_value(field, value):
    """Render a string or a list of strings; an error names the field and the type, since the value can be a secret."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if not isinstance(value, list):
        raise ValueError(f"{field} is {type(value).__name__}, not a string or a list of strings")
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(f"{field}[{index}] is {type(item).__name__}, not a string")
    return "[" + ", ".join(toml_value(field, item) for item in value) + "]"


def toml_table(name, entry):
    """Render one managed table and prove that it parses back to `entry`."""
    key = toml_key(name)
    lines = [TAG + json.dumps(name), f"[mcp_servers.{key}]"]
    lines += [f"{field} = {toml_value(field, entry[field])}" for field in ("command", "args", "url") if field in entry]
    env = entry.get("env") or {}
    if not isinstance(env, dict):
        raise ValueError("env is not a table")
    if env:
        lines.append(f"[mcp_servers.{key}.env]")
        lines += [f"{toml_key(k)} = {toml_value(f'env.{toml_key(k)}', v)}" for k, v in env.items()]
    text = "\n".join(lines) + "\n"
    if tomllib.loads(text)["mcp_servers"][name] != entry:
        raise ValueError("does not read back as the same entry")
    return text


def find_statements(text):
    """Split valid TOML into headers, key/value pairs, comments and blank lines; a value can span lines."""
    statements, pending = [], ""
    for line in re.findall(r"[^\n]*\n|[^\n]+", text):
        pending += line
        try:
            tomllib.loads(pending)
        except tomllib.TOMLDecodeError:
            continue
        statements.append(pending)
        pending = ""
    return statements + ([pending] if pending else [])


def get_header_path(statement):
    """The key path of a `[table]` or `[[array]]` header, or None for any other statement."""
    if not statement.lstrip().startswith("["):
        return None
    path, value = [], tomllib.loads(statement)
    while value:
        if isinstance(value, list):
            value = value[0]
            continue
        key, value = next(iter(value.items()))
        path.append(key)
    return tuple(path)


def is_comment(statement):
    return statement.lstrip().startswith("#")


def get_tag_name(statement):
    return json.loads(statement[len(TAG):]) if statement.startswith(TAG) else None


def is_tag_of_a_table(statements, index):
    """True when the next header, key or value after this tag is the table of the server it names."""
    following = (item for item in statements[index + 1:] if item.strip() and not is_comment(item))
    return get_header_path(next(following, "")) == ("mcp_servers", get_tag_name(statements[index]))


def managed_names(text):
    statements = find_statements(text)
    return [
        get_tag_name(item) for index, item in enumerate(statements)
        if item.startswith(TAG) and is_tag_of_a_table(statements, index)
    ]


def without_orphan_tags(text):
    statements = find_statements(text)
    return "".join(
        item for index, item in enumerate(statements)
        if not item.startswith(TAG) or is_tag_of_a_table(statements, index)
    )


def without_managed(text, name):
    """Remove the server `name` with every table below it; comments stay."""
    server = ("mcp_servers", name)
    kept, inside = [], False
    for item in find_statements(text):
        path = get_header_path(item)
        if path is not None:
            inside = path[:2] == server
        if get_tag_name(item) != name and (not inside or is_comment(item)):
            kept.append(item)
    return "".join(kept)


def with_managed(text, name, table):
    """Put `table` in the place of the tables Twins wrote for `name`; its other tables and all comments stay."""
    server = ("mcp_servers", name)
    written = (server, (*server, "env"))
    kept, inside = [], False
    for item in find_statements(text):
        path = get_header_path(item)
        if path is not None:
            inside = path in written
        if get_tag_name(item) == name:
            kept.append(table)
            table = ""
        elif not inside or is_comment(item) or not item.strip():
            kept.append(item)
    return "".join(kept)
