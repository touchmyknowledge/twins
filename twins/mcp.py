"""Convert MCP server entries between Claude JSON and Codex TOML."""

import json
import re
import tomllib

from twins.access import LIMIT_KEYS

COMMON = {"command", "args", "env", "env_vars", "url"}
FILLED = "it has a ${...} that Codex takes literally and Claude would fill"
PLACEHOLDER = re.compile(r"\$\{[^}]*\}")
TAG = "# twins-managed mcp_servers "


def has_placeholder(value):
    if isinstance(value, list):
        return any(has_placeholder(item) for item in value)
    return isinstance(value, str) and PLACEHOLDER.search(value) is not None


def split_env(env):
    """(names passed on by reference, the other variables): `X: ${X}` is `env_vars` in Codex."""
    names = [name for name, value in env.items() if value == f"${{{name}}}"]
    return names, {name: value for name, value in env.items() if name not in names}


def find_copied_env(server):
    """The variables of a server entry whose value itself would be written."""
    env = server.get("env")
    return sorted(name for name, value in env.items() if value != f"${{{name}}}") if isinstance(env, dict) else []


def get_copy_refusal(server):
    names = ", ".join(find_copied_env(server))
    return (f"its env holds the values of {names}; not copied. Write each as a reference to a variable of the "
            "same name, or run with --copy-env")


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
    if isinstance(entry.get("env"), dict):
        names, entry["env"] = split_env(entry["env"])
        if names:
            entry["env_vars"] = names
    texts = [entry.get("command"), entry.get("args"), entry.get("url")]
    if isinstance(entry.get("env"), dict):
        texts += entry["env"].values()
    if any(has_placeholder(text) for text in texts):
        return None, ["it has a ${...} that Codex does not fill"]
    return without_empty_env(entry), unknown


def without_empty_env(entry):
    return {key: value for key, value in entry.items() if not (key == "env" and value == {})}


def codex_to_claude(server):
    if server.get("enabled") is False:
        return None, ["disabled in Codex, not migrated"]
    if "enabled_tools" in server or server.get("disabled_tools"):
        return None, ["Codex limits its tools and Claude has no such limit for one server; not migrated"]
    unknown = sorted(set(server) - COMMON - {"tools", "enabled", "disabled_tools"})
    if not isinstance(server.get("env", {}), dict) or not isinstance(server.get("env_vars", []), list):
        return None, ["env is not a table or env_vars is not a list"]
    if isinstance(server.get("command"), str):
        entry = {"type": "stdio", "command": server["command"]}
        entry.update({key: server[key] for key in ("args", "env") if key in server})
        texts = [entry["command"], entry.get("args"), *entry.get("env", {}).values()]
        if any(has_placeholder(text) for text in texts):
            return None, [FILLED]
        names = server.get("env_vars", [])
        if not all(isinstance(name, str) for name in names):
            return None, ["env_vars with a source have no Claude equivalent"]
        if names:
            entry["env"] = dict({name: f"${{{name}}}" for name in names}, **entry.get("env", {}))
        return without_empty_env(entry), unknown
    if isinstance(server.get("url"), str):
        if has_placeholder(server["url"]):
            return None, [FILLED]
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


def get_limit_value(field, value):
    return str(value).lower() if isinstance(value, bool) else toml_value(field, value)


def get_tag(name):
    return TAG + json.dumps(name) + "\n"


def toml_table(name, entry):
    """Render one managed table and prove that it parses back to `entry`."""
    key = toml_key(name)
    lines = [get_tag(name).rstrip("\n"), f"[mcp_servers.{key}]"]
    lines += [f"{field} = {toml_value(field, entry[field])}" for field in ("command", "args", "env_vars", "url") if field in entry]
    lines += [f"{field} = {get_limit_value(field, entry[field])}" for field in LIMIT_KEYS if field in entry]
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
    statements, pending, end = [], "", ""
    for line in re.findall(r"[^\n]*\n|[^\n]+", text):
        if not pending:
            long_text = re.match(r"""[^=\n]*=\s*(\"{3}|'{3})""", line)
            end = re.escape(long_text[1]) if long_text else r"""\"{3}|'{3}|[\]}]"""
        can_end_here = not pending or re.search(end, line)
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


def is_live_tag(statements, index):
    """True when the next table after this tag belongs to the server it names, and the server has its own table."""
    server = ("mcp_servers", get_tag_name(statements[index]))
    later = [path for path in map(get_header_path, statements[index + 1:]) if path is not None]
    return server in later and later[0][:2] == server


def find_managed(text):
    """(`text` without the tags that have no table, names of the live tags, names of the others)."""
    statements = find_statements(text)
    kept, live, orphans = [], [], []
    for index, item in enumerate(statements):
        name = get_tag_name(item)
        if name is None:
            kept.append(item)
        elif is_live_tag(statements, index):
            kept.append(item)
            live.append(name)
        else:
            orphans.append(name)
    return "".join(kept), live, orphans


def managed_names(text):
    _, live, _ = find_managed(text)
    return live


def without_managed(text, name):
    """Remove the server `name` with every table below it; comments stay."""
    kept = []
    for path, items in find_regions(text):
        if path[:2] == ("mcp_servers", name):
            items = filter(is_comment, items)
        kept += [item for item in items if get_tag_name(item) != name]
    return "".join(kept)


def split_trailing_comments(items):
    """(items up to the last setting, comments and blank lines after it)."""
    end = len(items)
    while end and is_comment_or_blank(items[end - 1]):
        end -= 1
    return items[:end], items[end:]


def is_limit_setting(statement):
    return not is_comment_or_blank(statement) and next(iter(tomllib.loads(statement))) in LIMIT_KEYS


def create_config_with_limits(text, name, limits):
    """Set the limits of the server `name`; everything else in its tables stays as it is."""
    lines = [f"{field} = {get_limit_value(field, limits[field])}\n" for field in LIMIT_KEYS if field in limits]
    kept = []
    for path, items in find_regions(text if text.endswith("\n") else text + "\n"):
        if path == ("mcp_servers", name):
            items = [items[0], *lines, *(item for item in items[1:] if not is_limit_setting(item))]
        kept += items
    return "".join(kept)


def create_config_with_server(text, name, table):
    """Write the managed server `name` anew in its place; of its old text only tool approvals and comments stay."""
    server = ("mcp_servers", name)
    new = {path: "".join(items) for path, items in find_regions(table)}
    regions = find_regions(text if text.endswith("\n") else text + "\n")
    present = {path for path, _ in regions}
    added = "".join(tables for path, tables in new.items() if path != server and path not in present)
    kept = []
    for path, items in regions:
        if path[:2] != server or path[2:3] == ("tools",):
            kept += items
        elif path == server:
            body = [item for item in items[1:] if is_comment_or_blank(item) or is_tool_setting(item)]
            settings, comments = split_trailing_comments(body)
            kept += [new[server], *settings, added, *comments]
        else:
            kept += [new.get(path, ""), *filter(is_comment_or_blank, items)]
    return "".join(kept)
