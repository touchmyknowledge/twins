"""Direction 1: Codex reads the live Claude Code setup."""

import contextlib
import re
import tomllib

from twins import mcp
from twins.codex_servers import CodexServers
from twins.hooks import report_hook_files, with_bridge
from twins.plan import FALLBACK, MARKER, RUNTIME, Plan, codex_home, is_bridge_command, load_runtime_shared, read_json
from twins.skills import codex_adapter, command_adapter, get_policy_path, is_adapter, is_own_policy, plan_codex_adapter, plan_exclude

PATH_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep", "NotebookEdit", "WebFetch")
RUNTIME_FILES = ("bridge.py", "hook_runner.py", "shared.py", "workflow.mjs", "INSTRUCTIONS.md")


def plan_claude_to_codex(home, project=None, copies_env=False):
    plan = Plan(home, "claude-to-codex")
    plan.copies_env = copies_env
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
    files = [claude / "settings.json"]
    if project is not None:
        files += [project / ".claude/settings.json", project / ".claude/settings.local.json"]
    report_hook_files(
        plan,
        files + find_plugin_hook_files(home, files),
        is_bridge_command,
    )
    report_permissions(plan, claude, project)
    plan.needs_source("all adapters and links", "read the Claude files live; keep them in place")
    return plan


def find_plugin_hook_files(home, settings_files):
    """The hook files of every plugin that one of the settings files enables, as the bridge merges them."""
    enabled = {}
    for path in settings_files:
        enabled.update(read_json(path, {}).get("enabledPlugins", {}))
    shared, found = load_runtime_shared(), []
    for identifier in (name for name, active in enabled.items() if active):
        with contextlib.suppress(FileNotFoundError, KeyError, ValueError):
            found.append(shared.plugin_root(home, identifier) / "hooks/hooks.json")
    return found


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
    servers = CodexServers(
        plan,
        settings,
        config,
        text,
    )
    text = servers.get_text(home)
    tomllib.loads(text)
    changed = text != original
    if changed and not plan.write(path, text):
        del plan.notes[noted:]
        return
    if changed or mcp.TAG in text:
        plan.mark_private(path)
    if not changed and (MARKER in text or mcp.TAG in text):
        plan.in_place.add(path)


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
