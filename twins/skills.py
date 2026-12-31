"""Skill adapters: a small SKILL.md in the target that points at the live source skill."""

import json
from pathlib import Path
import re
import subprocess

from twins.plan import LEGACY_MARKER, MARKER

POLICY_MARK = f"# {MARKER}\n"


def skill_description(source):
    text = source.read_text()
    if not text.startswith("---"):
        raise ValueError(f"No frontmatter: {source}")
    front = text.split("---", 2)[1]
    match = re.search(r"^description:\s*(.*)((?:\n[ \t]+[^\n]*)*)", front, re.M)
    if not match:
        raise ValueError(f"No description: {source}")
    first, rest = match.groups()
    block = first.strip() in (">", "|", ">-", "|-")
    description = " ".join(rest.split()) if block else " ".join((first + rest).split())
    if description.startswith(('"', "'")) and description[-1:] == description[:1]:
        description = description[1:-1]
    return description.replace("<", "‹").replace(">", "›")


def adapter_text(name, description, body, extra=""):
    return ("---\nname: " + name + "\ndescription: " + json.dumps(description, ensure_ascii=False)
            + "\n" + extra + "---\n\n" + MARKER + "\n\n" + body)


def codex_adapter(name, source):
    return adapter_text(name, skill_description(source),
        f"Read `{source}` in full and follow the current source instructions.\n"
        f"Resolve all relative references against `{source.parent}`.\n"
        "Use the tool-name translations in `~/.codex/twins/INSTRUCTIONS.md`.\n"
        "Claude instructions do not create missing tools, models or permissions.\n")


def command_adapter(name, source):
    return adapter_text(name, f"Run the Claude command /{name} when the user asks for it.",
        f"Read `{source}` in full and follow it. Replace `$ARGUMENTS` with the user's arguments.\n"
        "Use the tool-name translations in `~/.codex/twins/INSTRUCTIONS.md`.\n")


def claude_adapter(name, source):
    return adapter_text(name, skill_description(source),
        f"Read `{source}` in full and follow the current source instructions.\n"
        f"Resolve all relative references against `{source.parent}`.\n"
        "The source was written for Codex: its shell tool is Bash, `apply_patch` is Edit or Write,\n"
        "and its question tool is AskUserQuestion.\n",
        extra="disable-model-invocation: true\n" if is_explicit_in_codex(source) else "")


def is_adapter(path):
    """A Twins or legacy adapter has its marker as the first line after the frontmatter."""
    body = path.read_text(errors="replace").partition("\n---\n\n")[2]
    return body.startswith((MARKER + "\n", LEGACY_MARKER + "\n"))


def can_write_skill(target):
    if target.is_symlink() or target.parent.is_symlink():
        return False
    if not target.exists():
        return True
    body = target.read_text(errors="replace").partition("\n---\n\n")[2]
    return target.is_file() and body.startswith(MARKER + "\n")


def is_explicit_in_claude(source):
    """True when Claude itself may not start this skill or command."""
    text = source.read_text()
    front = text.split("---", 2)[1] if text.startswith("---") and text.count("---") > 1 else ""
    return re.search(r"^disable-model-invocation:\s*[\"']?(true|yes|on)\b", front, re.M | re.I) is not None


def get_policy_path(target):
    return target.parent / "agents/openai.yaml"


def is_explicit_in_codex(source):
    policy = get_policy_path(source)
    return policy.is_file() and re.search(
        r"^\s*allow_implicit_invocation:\s*false\b", policy.read_text(errors="replace"), re.M) is not None


def plan_codex_adapter(plan, target, source, build):
    """An adapter for Codex; a skill only the user may start keeps that limit, or is not migrated."""
    policy = get_policy_path(target)
    is_explicit = is_explicit_in_claude(source)
    is_own = policy.is_file() and not policy.is_symlink() and policy.read_text(errors="replace").startswith(POLICY_MARK)
    if is_explicit and (policy.exists() or policy.is_symlink()) and not is_own:
        plan.conflict(policy, f"kept; {source} is not linked, because only the user may start it")
        return False
    if not plan_adapter(plan, target, source, build):
        return False
    if is_explicit or is_own:
        plan.write(policy, POLICY_MARK + f"policy:\n  allow_implicit_invocation: {str(not is_explicit).lower()}\n")
    return True


def plan_adapter(plan, target, source, build):
    """Plan one adapter; a native or foreign skill in the target is kept and reported."""
    if plan.is_planned(target):
        plan.conflict(target, f"name already taken by another source; {source} not linked")
        return False
    if not can_write_skill(target):
        plan.conflict(target, f"native skill kept; {source} not linked")
        return False
    try:
        content = build(target.parent.name, source)
    except ValueError as error:
        plan.skip(source, str(error))
        return False
    return plan.write(target, content)


def plan_exclude(plan, project, paths):
    """Keep generated project files out of `git status` through the repository's info/exclude."""
    if not paths:
        return
    result = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        return
    exclude = Path(result.stdout.strip())
    text = plan.current_text(exclude) or ""
    lines = ["/" + str(path.relative_to(project)) for path in paths]
    missing = [line for line in lines if line not in text.splitlines()]
    plan.infrastructure.add(exclude)
    if not missing:
        return
    prefix = text if not text or text.endswith("\n") else text + "\n"
    plan.write(exclude, prefix + "# " + MARKER + "\n" + "\n".join(missing) + "\n")
