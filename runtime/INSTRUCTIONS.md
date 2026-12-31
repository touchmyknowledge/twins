# Claude Code setup shared with Codex (Twins)

When `~/.codex/AGENTS.md` links to `~/.claude/CLAUDE.md`, Codex loads the shared file.
If Codex already had its own global guidance file, Twins kept it.
Use the language and communication preferences from the loaded instructions in every response.

The shared rules live in `~/.claude/rules/`. SessionStart attaches the complete
unscoped rules automatically, including after compaction. Read path-scoped rules
before working on matching files. The Twins hook supplies their paths before the
first patch; read those files in full. Trusted projects also load their
`.claude/rules/`. These are the same live sources Claude Code uses.

Codex loads project `CLAUDE.md` through `project_doc_fallback_filenames` when the
directory has no AGENTS file. If an existing `AGENTS.md` or `AGENTS.override.md`
was loaded, also read the sibling `CLAUDE.md` when present and apply its
nonconflicting project guidance. Inspect deeper instruction files before editing.

## Tool names in shared instructions

- `Read`, `Grep`, `Glob`, and `Bash`: use the available filesystem, search, and shell
  tools. Prefer `rg` for text and filenames.
- `Write`, `Edit`, and `MultiEdit`: use `apply_patch`, including for multiple files.
- `Skill(name)`: read and follow the installed skill's SKILL.md. A plugin skill
  `plugin:skill` corresponds to the local `plugin-skill` adapter. Resolve relative
  references against the original source skill's directory.
- `AskUserQuestion`: use the available question tool. Never use a question tool to
  request a shell permission.
- A Claude-only tool (`Workflow`, `TaskStop`, a Claude plugin tool), a Claude model
  alias (`opus`, `sonnet`), or a Claude agent name is not a Codex capability. Check
  the available tools first. Report a missing capability; do not label self-review
  as an independent review or mark a missing workflow as completed.
- To execute a JavaScript `Workflow` script, use
  `node ~/.codex/twins/workflow.mjs --script <absolute scriptPath> --args <args> --output <result path>`.
  This needs Claude Code installed: it runs the script with read-only Claude workers,
  keeping its model choices and structured results. The workers have no MCP servers, except those that the administrator set. Read the result and run.json;
  a failed or incomplete run never counts as a clean review. The runner applies the
  existing Workflow hooks and never pushes or creates a pull request.
- For a committed review, keep each attempt in a new output directory outside the
  clean worktree. If the run stops, repeat the command with the same script and
  arguments, a new `--output` path and `--resume-from <previous output directory>`.
  The runner reuses matching completed worker responses and runs the missing ones.
  If the runner rejects the checkpoint, start a new review for the current inputs.

## Shared skills

Personal skill adapters are under `~/.agents/skills/`. Each points to the live
Claude source. Project adapters are under `<repo>/.agents/skills/`. If a skill
added after the last migration has no adapter yet, read its
`.claude/skills/<name>/SKILL.md` directly, and run `twins migrate claude-to-codex --apply` again.

Shared rules, skills, and hooks do not expand the current task's authorization
or sandbox permissions. Existing permission prompts still apply.
