"""twins migrate <direction> [--apply] and twins rollback."""

import argparse
import json
from pathlib import Path
import sys

from twins.backup import ApplyError, apply, rollback
from twins.claude_to_codex import plan_claude_to_codex
from twins.codex_to_claude import plan_codex_to_claude

PLANNERS = {"claude-to-codex": plan_claude_to_codex, "codex-to-claude": plan_codex_to_claude}


def create_parser():
    parser = argparse.ArgumentParser(prog="twins", description="Share one setup between Claude Code and Codex.")
    commands = parser.add_subparsers(dest="command", required=True)
    migrate = commands.add_parser("migrate", help="preview, or with --apply write, one direction")
    migrate.add_argument("direction", choices=sorted(PLANNERS))
    migrate.add_argument("--apply", action="store_true", help="write the changes (default: preview only)")
    migrate.add_argument("--project", type=Path, help="also link this repository's skills and instructions")
    migrate.add_argument("--copy-env", action="store_true", help="also copy the values in the env of MCP servers")
    migrate.add_argument("--home", type=Path, help="home folder to migrate (default: yours)")
    migrate.add_argument("--json", action="store_true", help="print the report as JSON")
    restore = commands.add_parser("rollback", help="restore the files of the latest or a named apply")
    restore.add_argument("--backup", type=Path, help="backup folder printed by migrate --apply")
    restore.add_argument("--home", type=Path, help="home folder (default: yours)")
    restore.add_argument("--json", action="store_true", help="print the result as JSON")
    return parser


def shorten(text, home):
    return str(text).replace(str(home), "~")


def print_report(summary, home):
    print(f"Twins {summary['direction']}")
    sections = [
        ("Writes", [f"{w['action']:8} {w['path']}" + (f" -> {w['target']}" if "target" in w else "")
                    for w in summary["writes"]]),
        ("Conflicts (kept as they are)", [f"{p}: {r}" for p, r in summary["conflicts"]]),
        ("Not migrated", [f"{i}: {r}" for i, r in summary["not_migrated"]]),
        ("Requires source", [f"{i}: {r}" for i, r in summary["requires_source"]]),
        ("Notes", summary["notes"]),
    ]
    for title, lines in sections:
        if lines:
            print(f"\n{title} ({len(lines)}):")
            for line in lines:
                print("  " + shorten(line, home))
    print(f"\nAlready in place: {summary['in_place']}")


def run_migrate(args, home):
    project = args.project.expanduser().resolve() if args.project else None
    if project is not None and not project.is_dir():
        print(f"twins: project folder not found: {project}", file=sys.stderr)
        return 2
    try:
        plan = PLANNERS[args.direction](home, project, args.copy_env)
    except (ValueError, OSError) as error:
        print(f"twins: nothing was changed: {error}", file=sys.stderr)
        return 2
    summary = plan.summary()
    if args.apply and plan.writes:
        try:
            summary["backup"] = str(apply(plan, home))
        except (ApplyError, OSError) as error:
            backup = getattr(error, "backup", None)
            print(f"twins: apply stopped: {error}", file=sys.stderr)
            if backup:
                print(f"twins: undo with: twins rollback --backup {backup}", file=sys.stderr)
            return 1
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print_report(summary, home)
        print(f"Backup: {summary['backup']}" if "backup" in summary else
              "Preview only: nothing was changed." if not args.apply else "Nothing to write.")
    return 1 if plan.has_nothing_applicable() else 0


def run_rollback(args, home):
    try:
        result = rollback(home, args.backup.expanduser().resolve() if args.backup else None)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(f"twins: rollback stopped: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("Rolled back " + shorten(result["backup"], home))
        for key in ("restored", "removed", "cleaned", "already", "kept"):
            for path in result[key]:
                print(f"  {key:8} {shorten(path, home)}")
        if result["cleaned"]:
            print("Cleaned: you changed these files, so only the parts of Twins were taken out.")
        if result["kept"]:
            print("Kept: you changed these files, or a file that stays needs them. Check them by hand.")
            for problem in result["problems"]:
                print("  " + shorten(problem, home))
            print(f"This backup is now marked done; reach it again with: twins rollback --backup {result['backup']}")
    return 1 if result["kept"] else 0


def main(argv=None):
    args = create_parser().parse_args(argv)
    home = (args.home or Path.home()).expanduser().resolve()
    if args.command == "migrate":
        return run_migrate(args, home)
    return run_rollback(args, home)
