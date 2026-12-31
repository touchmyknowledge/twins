"""Direction 1: Codex reads the live Claude Code setup."""

import re
import tomllib

from twins import access, mcp
from twins.hooks import with_bridge
from twins.plan import FALLBACK, MARKER, RUNTIME, Plan, codex_home, load_runtime_shared, read_json
from twins.unmerge import get_server_digest
from twins.skills import codex_adapter, command_adapter, get_policy_path, is_adapter, is_own_policy, plan_codex_adapter, plan_exclude

PATH_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep", "NotebookEdit", "WebFetch")
RUNTIME_FILES = ("bridge.py", "shared.py", "workflow.mjs", "INSTRUCTIONS.md")


def plan_claude_to_codex(home, project=None):
    plan = Plan(home, "claude-to-codex")
    claude, codex = home / ".claude", codex_home(home)
    settings = read_json(claude / "settings.json", {})
    plan_instructions(plan, claude / "CLAUDE.md", codex / "AGENTS.md")
    for name in RUNTIME_FILES:
        plan.write(codex / "twins" / name, (RUNTIME / name).read_text())
        plan.infrastructure.add(codex / "twins" / name)
    plan.needs_source("workflow.mjs", "runs Claude workflows through the `claude` CLI; needs Claude Code installed")
    plan_config(
        plan,
        home,
        settings,
        codex / "config.toml",
    )
    plan_skills(plan, home, settings, project)
    plan_hooks(plan, codex / "hooks.json", codex / "twins/bridge.py")
    report_permissions(plan, claude, project)
    plan.needs_source("all adapters and links", "read the Claude files live; keep them in place")
    return plan


def plan_instructions(plan, source, target):
    if not source.is_file():
        plan.note(f"No {source}; global instructions not linked.")
        return
    if source.resolve() == target.resolve():
        plan.note(f"{source} already reads {target}; no link back.")
        return
    if target.is_file() and not target.is_symlink() and target.read_bytes() == source.read_bytes():
        plan.in_place.add(target)
        plan.note(f"{target} is an identical copy of {source}; kept as is.")
        return
    plan.link(target, source)


def plan_config(
    plan,
    home,
    settings,
    path,
):
    original = text = plan.current_text(path) or ""
    try:
        config = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path} is not valid TOML: {error}") from error
    fallback = config.get("project_doc_fallback_filenames")
    if fallback is None:
        text = FALLBACK + text
    elif "CLAUDE.md" not in fallback:
        plan.conflict(path, "project_doc_fallback_filenames is set; add \"CLAUDE.md\" by hand")
    noted = len(plan.notes)
    text = plan_servers(
        plan,
        home,
        settings,
        config,
        text,
    )
    tomllib.loads(text)
    changed = text != original
    if changed and not plan.write(path, text):
        del plan.notes[noted:]
        return
    if changed or mcp.TAG in text:
        plan.mark_private(path)
    if not changed and (MARKER in text or mcp.TAG in text):
        plan.in_place.add(path)


def find_common(server):
    return mcp.without_empty_env({key: value for key, value in server.items() if key in mcp.COMMON})


def keep_earlier(plan, text, settings, name, existing, managed):
    """Leave the entry of an earlier run when the server cannot be converted, but with the limits of today."""
    if name not in managed:
        return text
    plan.note(f"MCP server {name}: the entry of an earlier run is kept; it can be out of date.")
    current = existing[name]
    limits = access.get_limits_to_write(settings, name, current)
    if has_limits(current, limits):
        return text
    return mcp.create_config_with_limits(text, name, limits)


def has_limits(server, limits):
    return all(server.get(key) == value for key, value in limits.items())


def find_allowed_servers(plan, settings, servers):
    """The servers Claude itself lets the user reach, and the reasons for the others."""
    allowed, refused = {}, {}
    for name, server in servers.items():
        reason = access.find_refusal(
            settings,
            name,
            server,
        ) if isinstance(server, dict) else None
        if reason is None:
            allowed[name] = server
            continue
        refused[name] = reason
        plan.skip(f"MCP server {name}", f"{reason}; not migrated")
    return allowed, refused


def note_projects(plan, projects, name):
    folders = access.find_projects_without(projects, name)
    if folders:
        plan.note(f"MCP server {name} is disabled in Claude for {', '.join(folders)}; Codex starts it there too. "
                  f"To stop it, set `enabled = false` for it in the `.codex/config.toml` of the project.")


def plan_servers(
    plan,
    home,
    settings,
    config,
    text,
):
    state = home / ".claude.json"
    source = read_json(state, None)
    existing = config.get("mcp_servers", {})
    text, managed, orphans = mcp.find_managed(text)
    for name in orphans:
        if name in existing and name not in managed:
            plan.note(f"MCP server {name}: its table does not follow its Twins tag; Twins takes the server as yours.")
    if source is None:
        if managed:
            plan.note(f"No {state}; the MCP servers of an earlier run are kept.")
        return text
    servers, refused = find_allowed_servers(
        plan,
        settings,
        source.get("mcpServers", {}),
    )
    for name, server in servers.items():
        entry, unknown = mcp.claude_to_codex(server)
        for key in unknown:
            plan.skip(f"MCP server {name}: {key}", "no Codex equivalent")
        if entry is None:
            text = keep_earlier(
                plan,
                text,
                settings,
                name,
                existing,
                managed,
            )
            continue
        note_projects(plan, source.get("projects", {}), name)
        is_users = name in existing and name not in managed
        get_limits = access.get_limits if is_users else access.get_limits_to_write
        limits = get_limits(settings, name, existing.get(name, {}))
        if name in existing:
            current = find_common(existing[name])
            extra = access.find_extra_limits(settings, name, existing[name]) if name in managed else []
            if extra:
                plan.note(f"MCP server {name}: these limits stay in Codex, no rule of Claude asks for them now: "
                          f"{', '.join(extra)}.")
            approved = access.find_approved_tools(settings, name, existing[name])
            if approved:
                plan.note(f"MCP server {name}: Claude asks about it, but you approved these tools in Codex: "
                          f"{', '.join(approved)}.")
            if current == entry and has_limits(existing[name], limits):
                plan.in_place.add(f"mcp:{name}")
                continue
            if name not in managed:
                is_same = current == entry
                plan.conflict(f"MCP server {name}", "Codex already has this server without the limits of Claude; kept"
                              if is_same else "Codex already has a different server with this name; kept")
                continue
            if current == entry:
                text = mcp.create_config_with_limits(text, name, limits)
                continue
        entry = dict(entry, **limits)
        try:
            table = mcp.toml_table(name, entry)
        except ValueError as error:
            plan.skip(f"MCP server {name}", str(error))
            text = keep_earlier(
                plan,
                text,
                settings,
                name,
                existing,
                managed,
            )
            continue
        plan.added_servers.setdefault(codex_home(home) / "config.toml", {})[name] = get_server_digest(entry)
        if name in managed:
            text = mcp.create_config_with_server(text, name, table)
            dropped = sorted(set(existing[name]) - mcp.COMMON - {"tools", *access.LIMIT_KEYS})
            dropped += [f"env.{key}" for key in sorted(set(current.get("env", {})) - set(entry.get("env", {})))]
            if dropped:
                plan.note(f"MCP server {name}: written from Claude again; no longer in Codex: {', '.join(dropped)}.")
        else:
            text = text.rstrip("\n") + ("\n\n" if text.strip() else "") + table
    if config.get("approval_policy") == "never" and any(name not in refused for name in servers):
        plan.note("Codex has approval_policy \"never\": it refuses a tool of an MCP server that it would have to ask about.")
    for name in refused:
        if name in existing and name not in managed:
            plan.conflict(f"MCP server {name}", "Codex has its own server with this name, which Claude does not allow; kept")
    for name in managed:
        if name not in servers:
            text = mcp.without_managed(text, name)
            reason = refused.get(name, "Claude no longer has it")
            plan.note(f"MCP server {name}: removed from Codex, because {reason}.")
    for location, values in source.get("projects", {}).items():
        if isinstance(values, dict) and values.get("mcpServers"):
            plan.skip(f"MCP servers of project {location}", "project-scoped servers are not migrated")
    return text


def plan_skills(plan, home, settings, project):
    claude, target = home / ".claude", home / ".agents/skills"
    for source in sorted((claude / "skills").glob("*/SKILL.md")):
        if is_adapter(source):
            plan.note(f"{source.parent.name}: Twins adapter of a Codex skill; not linked back.")
            continue
        plan_codex_adapter(plan, target / source.parent.name / "SKILL.md", source, codex_adapter)
    shared = load_runtime_shared()
    for identifier, enabled in settings.get("enabledPlugins", {}).items():
        if not enabled:
            continue
        try:
            root = shared.plugin_root(home, identifier)
        except (FileNotFoundError, KeyError, ValueError):
            plan.skip(f"plugin {identifier}", "enabled but not installed")
            continue
        prefix = identifier.split("@", 1)[0] + "-"
        for source in sorted((root / "skills").glob("*/SKILL.md")):
            plan_codex_adapter(plan, target / (prefix + source.parent.name) / "SKILL.md", source, codex_adapter)
        report_files(plan, root / "commands", "plugin command")
    for command in sorted((claude / "commands").glob("*.md")):
        plan_codex_adapter(plan, target / command.stem / "SKILL.md", command, command_adapter)
    nested = [path for path in (claude / "commands").rglob("*.md") if path.parent != claude / "commands"]
    for path in sorted(nested):
        plan.skip(path, "nested command not migrated")
    report_files(plan, claude / "agents", "Claude agent")
    if project is None:
        return
    report_files(plan, project / ".claude/commands", "project command")
    made = []
    for source in sorted((project / ".claude/skills").glob("*/SKILL.md")):
        destination = project / ".agents/skills" / source.parent.name / "SKILL.md"
        if is_adapter(source):
            continue
        if plan_codex_adapter(plan, destination, source, codex_adapter):
            made.append(destination)
            made += [path for path in [get_policy_path(destination)] if path in plan.writes or is_own_policy(path)]
    plan_exclude(plan, project, made)


def report_files(plan, folder, kind):
    for path in sorted(folder.rglob("*.md")):
        plan.skip(path, f"{kind} not migrated")


def plan_hooks(plan, path, script):
    hooks = read_json(path, {"hooks": {}})
    legacy = [
        handler.get("command", "")
        for groups in hooks.get("hooks", {}).values()
        for group in groups
        for handler in group.get("hooks", [])
        if "/claude-compat/" in handler.get("command", "")
    ]
    if legacy:
        plan.note(f"{path} also runs an older claude-compat bridge ({len(legacy)} handlers); remove it by hand.")
    plan.write_json(path, with_bridge(hooks, script, context_limits=True))
    plan.infrastructure.add(path)
    plan.note("Codex may ask you to review the new hooks; Twins does not change hook trust.")


def get_rule_shown(rule):
    """A permission rule without the text of its command, which can hold a secret."""
    if not isinstance(rule, str):
        return type(rule).__name__
    tool, bracket, text = rule.partition("(")
    if not bracket or tool in PATH_TOOLS:
        return rule
    program = re.match(r"[A-Za-z0-9_.-]+(?=[ :])", text) if tool == "Bash" else None
    return f"{tool}({program[0]} …)" if program else f"{tool}(…)"


def report_permissions(plan, claude, project):
    files = [claude / "settings.json"]
    if project is not None:
        files += [project / ".claude/settings.json", project / ".claude/settings.local.json"]
    for path in files:
        permissions = read_json(path, {}).get("permissions", {})
        for key, value in permissions.items():
            rules = value if isinstance(value, list) else [value]
            for rule in rules:
                plan.skip(f"{path} permissions.{key}: {get_rule_shown(rule)}", "not migrated")
