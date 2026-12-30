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
        can_end_here = not pending or re.search(r"\"{3}|'{3}|[\]}]", line)
        pending += line
        if not can_end_here:
            continue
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


def find_regions(text):
    """The statements grouped by table: (header path, statements with the header first); the root path is ()."""
    regions = [((), [])]
    for item in find_statements(text):
        path = get_header_path(item)
        if path is not None:
            regions.append((path, []))
        regions[-1][1].append(item)
    return regions


def is_comment(statement):
    return statement.lstrip().startswith("#")


def is_comment_or_blank(statement):
    return is_comment(statement) or not statement.strip()


def is_tool_setting(statement):
    """True for a `tools...` key, which holds the approvals of the user."""
    return not is_comment_or_blank(statement) and "tools" in tomllib.loads(statement)


def get_tag_name(statement):
    """The server a Twins tag names; None for any other statement, a comment that only looks like a tag included."""
    if not statement.startswith(TAG):
        return None
    try:
        name = json.loads(statement[len(TAG):])
    except ValueError:
        return None
    return name if isinstance(name, str) else None


def find_live_tags(statements):
    """The indexes of the tags with the table of their server somewhere after them."""
    live, tables = set(), set()
    for index in range(len(statements) - 1, -1, -1):
        tables.add(get_header_path(statements[index]))
        name = get_tag_name(statements[index])
        if name is not None and ("mcp_servers", name) in tables:
            live.add(index)
    return live


def managed_names(text):
    statements = find_statements(text)
    return [get_tag_name(statements[index]) for index in sorted(find_live_tags(statements))]


def create_config_without_orphan_tags(text):
    statements = find_statements(text)
    live = find_live_tags(statements)
    return "".join(
        item for index, item in enumerate(statements)
        if index in live or get_tag_name(item) is None
    )


def without_managed(text, name):
    """Remove the server `name` with every table below it; comments stay."""
    kept = []
    for path, items in find_regions(text):
        if path[:2] == ("mcp_servers", name):
            items = filter(is_comment, items)
        kept += [item for item in items if get_tag_name(item) != name]
    return "".join(kept)


def create_config_with_server(text, name, table):
    """Write the managed server `name` anew in its place; of its old text only tool approvals and comments stay."""
    server = ("mcp_servers", name)
    env_path = (*server, "env")
    new = {path: "".join(items) for path, items in find_regions(table)}
    regions = find_regions(text)
    has_env = any(path == env_path for path, _ in regions)
    kept = []
    for path, items in regions:
        if path[:2] != server or path[2:3] == ("tools",):
            kept += items
        elif path == server:
            body = [item for item in items[1:] if is_comment_or_blank(item) or is_tool_setting(item)]
            end = len(body)
            while end and is_comment_or_blank(body[end - 1]):
                end -= 1
            env = "" if has_env else new.get(env_path, "")
            kept += [new[server], *body[:end], env, *body[end:]]
        else:
            kept += [new.get(path, ""), *filter(is_comment_or_blank, items)]
    return "".join(kept)
