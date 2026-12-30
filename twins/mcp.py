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


def managed_names(text):
    return [json.loads(line[len(TAG):]) for line in text.splitlines() if line.startswith(TAG)]


def without_managed(text, name):
    """Remove the managed table of `name`: its tag line up to the next foreign header or tag, comments excepted."""
    key = toml_key(name)
    own = (f"[mcp_servers.{key}]", f"[mcp_servers.{key}.")
    kept, skipping = [], False
    for line in text.splitlines(keepends=True):
        if line.rstrip("\n") == TAG + json.dumps(name):
            skipping = True
            continue
        content = line.lstrip()
        if skipping and (line.startswith(TAG) or (content.startswith("[") and not content.startswith(own))):
            skipping = False
        if not skipping or content.startswith("#"):
            kept.append(line)
    return "".join(kept)
