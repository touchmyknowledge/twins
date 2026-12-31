"""Direction 2: Claude Code reads the live Codex setup."""

import tomllib

from twins import mcp
from twins.claude_to_codex import plan_instructions
from twins.hooks import foreign_commands, report_hook_files, with_bridge
from twins.plan import MARKER, RUNTIME, Plan, codex_home, is_bridge_command, read_json
from twins.skills import claude_adapter, is_adapter, plan_adapter, plan_exclude

PERMISSION_KEYS = ("approval_policy", "approvals_reviewer", "sandbox_mode", "sandbox_workspace_write",
                   "default_permissions", "permissions")


def plan_codex_to_claude(home, project=None, copies_env=False):
    plan = Plan(home, "codex-to-claude")
    plan.copies_env = copies_env
    claude, codex = home / ".claude", codex_home(home)
    config = read_config(codex / "config.toml")
    plan_instructions(plan, codex / "AGENTS.md", claude / "CLAUDE.md")
    if (codex / "AGENTS.override.md").exists():
        plan.skip(codex / "AGENTS.override.md", "Codex-only override file")
    for name in ("reverse_bridge.py", "hook_runner.py"):
        plan.write(claude / "twins" / name, (RUNTIME / name).read_text())
        plan.infrastructure.add(claude / "twins" / name)
    plan_skills(plan, home, codex, project)
    plan_hooks(plan, codex, claude / "settings.json", claude / "twins/reverse_bridge.py")
    report_hook_files(
        plan,
        [folder / "hooks.json" for folder in (codex, *([project / ".codex"] if project is not None else []))],
        is_bridge_command,
    )
    configs = [config] if project is None else [config, read_config(project / ".codex/config.toml")]
    for event in sorted({name for item in configs for name, value in item.get("hooks", {}).items() if isinstance(value, list)}):
        plan.skip(f"config.toml hooks.{event}", "the bridge reads hooks.json only; the hook does not run")
    plan_servers(plan, home, config, (codex / "config.toml"))
    if project is not None:
        plan_project_instructions(plan, project)
    report_permissions(plan, codex, config)
    plan.needs_source("all adapters and links", "read the Codex files live; keep them in place")
    return plan


def read_config(path):
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path} is not valid TOML: {error}") from error


def plan_project_instructions(plan, project):
    agents, claude_md = project / "AGENTS.md", project / "CLAUDE.md"
    if not agents.is_file():
        return
    content = f"{MARKER}\n@AGENTS.md\n"
    if claude_md.exists() and plan.current_text(claude_md) != content:
        plan.conflict(claude_md, "project CLAUDE.md exists; kept, AGENTS.md not imported")
        return
    if plan.write(claude_md, content):
        plan_exclude(plan, project, [claude_md])


def codex_skill_sources(root, claude_skills):
    for source in sorted(root.glob("*/SKILL.md")):
        if source.parent.name.startswith("."):
            continue
        if is_adapter(source) or source.resolve().is_relative_to(claude_skills.resolve()):
            continue
        yield source


def plan_skills(plan, home, codex, project):
    claude_skills = home / ".claude/skills"
    for source in codex_skill_sources(home / ".agents/skills", claude_skills):
        plan_adapter(plan, claude_skills / source.parent.name / "SKILL.md", source, claude_adapter)
    system = codex / "skills"
    for folder in sorted(system.iterdir() if system.is_dir() else []):
        plan.skip(folder, "Codex-managed skill folder")
    if project is None:
        return
    made = []
    project_skills = project / ".claude/skills"
    for source in codex_skill_sources(project / ".agents/skills", project_skills):
        destination = project_skills / source.parent.name / "SKILL.md"
        if plan_adapter(plan, destination, source, claude_adapter):
            made.append(destination)
    plan_exclude(plan, project, made)


def plan_hooks(plan, codex, path, script):
    settings = read_json(codex / "hooks.json", {})
    native = foreign_commands(settings, is_bridge_command)
    plan.note(f"Codex hooks run through the reverse bridge at each event: {len(native)} handlers today.")
    plan.write_json(path, with_bridge(read_json(path, {}), script, context_limits=False))
    plan.infrastructure.add(path)


def plan_servers(plan, home, config, config_path):
    path = home / ".claude.json"
    state = read_json(path, None)
    managed = set(mcp.managed_names(config_path.read_text())) if config_path.is_file() else set()
    if state is None and managed:
        plan.skip("MCP servers", f"no {path}; a new one without the servers that came from Claude would make "
                                 "the next claude-to-codex run remove them from Codex")
        return
    data = {} if state is None else state
    servers = dict(data.get("mcpServers", {}))
    for name, server in config.get("mcp_servers", {}).items():
        if name in managed:
            plan.note(f"MCP server {name} came from Claude through Twins; not copied back.")
            continue
        for tool, mode in mcp.approval_modes(server).items():
            plan.skip(f"MCP server {name}: tools.{tool}.approval_mode = {mode}", "not migrated")
        entry, unknown = mcp.codex_to_claude(server)
        if entry is None:
            stays = "; Claude still has a server with this name" if name in servers else ""
            plan.skip(f"MCP server {name}", "; ".join(unknown) + stays)
            continue
        for key in unknown:
            plan.skip(f"MCP server {name}: {key}", "no Claude equivalent")
        current = mcp.without_empty_env(servers[name]) if isinstance(servers.get(name), dict) else None
        if name in servers and current != entry:
            plan.conflict(f"MCP server {name}", "Claude already has a different server with this name; kept")
            continue
        if name in servers:
            plan.in_place.add(f"mcp:{name}")
            continue
        if mcp.find_copied_env(entry) and not plan.copies_env:
            plan.skip(f"MCP server {name}", mcp.get_copy_refusal(entry))
            continue
        servers[name] = entry
    if servers != data.get("mcpServers", {}):
        plan.write_json(path, dict(data, mcpServers=servers))
        plan.mark_private(path)
        plan.note("Claude Code rewrites ~/.claude.json often; a rollback may keep it and report it.")


def report_permissions(plan, codex, config):
    for key in PERMISSION_KEYS:
        if key in config:
            plan.skip(f"config.toml {key}", "not migrated")
    for location, values in config.get("projects", {}).items():
        if isinstance(values, dict) and "trust_level" in values:
            plan.skip(f"config.toml projects.{location}.trust_level", "not migrated")
    for rules in sorted((codex / "rules").glob("*.rules")):
        plan.skip(rules, "Codex command rules are not migrated")
