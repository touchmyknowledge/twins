<p align="center"><img src="assets/twins-logo.png" alt="Twins" width="160"></p>

# Twins

Twins lets Claude Code and Codex share one setup: instructions, skills, hooks and
MCP servers. It works in both directions. It links to your files instead of copying
them, so an edit in one tool is visible in the other at once.

## Requirements

- Python 3.11 or newer (standard library only).
- Node.js, only for running Claude `Workflow` scripts from Codex.
- Claude Code, only for the same `Workflow` runner.

## Usage

```sh
bin/twins migrate claude-to-codex              # preview: shows the plan, changes nothing
bin/twins migrate claude-to-codex --apply      # write, with a backup
bin/twins migrate codex-to-claude --apply      # the other direction
bin/twins migrate claude-to-codex --apply --copy-env   # also copy the env values of MCP servers
bin/twins migrate claude-to-codex --apply --project ~/code/my-repo
bin/twins rollback                             # undo the latest apply
bin/twins rollback --backup ~/.twins/backups/<folder>
```

Add `--json` for a machine-readable report, and `--home <dir>` to work on another
home folder (the tests use this).
When `CODEX_HOME` is set, Twins uses it as the Codex folder, as Codex does.

## What each direction does

| Item | Claude to Codex | Codex to Claude |
|---|---|---|
| Global instructions | `~/.codex/AGENTS.md` links to `~/.claude/CLAUDE.md` | `~/.claude/CLAUDE.md` links to `~/.codex/AGENTS.md` |
| Project instructions | Codex reads `CLAUDE.md` through `project_doc_fallback_filenames` | `--project`: a `CLAUDE.md` with `@AGENTS.md` where only `AGENTS.md` exists |
| Skills | an adapter in `~/.agents/skills` (and the project's `.agents/skills`) points at each Claude skill, plugin skill and command | an adapter in `~/.claude/skills` (and the project's `.claude/skills`) points at each skill in `~/.agents/skills` |
| Hooks | one bridge handler per event in `~/.codex/hooks.json`; it runs your Claude hooks at each Codex event | one bridge handler per event in `~/.claude/settings.json`; it runs your Codex hooks at each Claude event |
| MCP servers | written as `[mcp_servers.*]` tables in `~/.codex/config.toml` | written into `mcpServers` of `~/.claude.json` |

An adapter is a short `SKILL.md` with the same name and description as the source.
Its body tells the agent to read the source file. The source must stay where it is.
A skill added later gets an adapter on the next `--apply`.

## Guarantees

- A preview changes no file.
- `--apply` backs up every file it touches to `~/.twins/backups/<time>-<direction>/`
  before it writes, then reads every file back. A planning error stops the run before
  the first write.
- The values in the `env` of an MCP server are copied only with `--copy-env`; without it such a server is not
  migrated and the report names the variables. A reference to a variable of the same name (`"TOKEN": "${TOKEN}"`,
  `env_vars` in Codex) is carried by name. Codex fills no other `${...}`, so a server with one is not migrated.
  Values in `args` and `url` are copied as they are.
- A new `~/.codex/config.toml` or `~/.claude.json` is readable by its owner only (0600),
  because MCP `env` values can hold secrets. A file that already exists keeps its mode;
  the report has a note when other users can access it.
- Each new backup folder is open to its owner only (0700).
- Tables and whole-line comments between settings that you add to `~/.codex/config.toml` stay.
  For an MCP server that Twins migrated:
  - it is left untouched while its `command`, `args`, `url` and `env` equal those in Claude;
  - when only a limit changed, only the limit is written;
  - when they differ, Twins writes the server from Claude again. Tool approvals stay. Other settings that
    you added to it are removed, and the report names them, `env` variables included;
  - when it can no longer be converted, its earlier entry stays, with a note in the report;
  - when it is gone from Claude, all its tables are removed, with a note in the report.
- Codex asks before every tool of a migrated MCP server (`default_tools_approval_mode = "prompt"`), as Claude does,
  unless an `allow` rule of Claude names the whole server or you chose another mode in Codex. With
  `approval_policy = "never"` Codex refuses such a call instead.
- Limits of Claude on an MCP server go with it. A denied tool becomes `disabled_tools`; an `ask` rule makes Codex
  ask for every tool of the server, except those you approved in Codex; the report names them. A server that Claude denies, or whose deny rule Codex cannot express, is not
  migrated, and an earlier entry is removed. Limits that are in Codex already stay, and the report names those that no rule asks for.
  Twins never carries an `allow` rule. A tool whose real name has characters other than letters, digits, `_` and `-`
  is not recognised in a deny rule: Claude writes `_` for them.
- Twins reads `~/.claude/settings.json` only. When Claude has managed settings, the report says to compare them by hand.
- A server with `enabled_tools` or `disabled_tools` in Codex is not migrated to Claude.
- A skill that only the user may start (`disable-model-invocation`, `allow_implicit_invocation: false`) keeps that limit.
- When `~/.claude.json` is missing, `claude-to-codex` keeps every migrated server, and `codex-to-claude`
  migrates no MCP server if some of them came from Claude.
- A bridge runs the hooks of one event at the same time and gives each 600 seconds, as both clients do
  (30 for a `UserPromptSubmit` hook of Claude). A hook with
  `onFailure: "block"` that fails or runs out of time refuses the call. The report names the hooks a bridge cannot
  run as their own client does: `http`, `prompt`, `agent` and `mcp_tool` handlers, other events, hooks in
  `config.toml`, an `if` condition (ignored) and `async` (the answer is lost). It reads the global settings, the
  plugins and, with `--project`, that project.
- The report shows a `Bash` permission rule by its program only, and a bridge names a failed hook by its
  script, because a command can hold a secret.
- The report never shows an unsupported value inside MCP `args` or `env`, because it can be
  a secret; it names the place and the type instead.
- Temporary files get a random name. Twins never removes a file that it did not create.
  A killed run can leave a `*.twins-tmp` file behind; delete it by hand.
- A second `--apply` with no source change writes nothing.
- Content that already exists in the target is kept and reported as a conflict:
  a real `AGENTS.md` or `CLAUDE.md`, a native skill with the same name, a different
  MCP server with the same name. The exit code is 1 only when every item was a conflict.
- Running both directions creates no loop: a bridge never calls a bridge, and an
  adapter never points at an adapter.
- `rollback` restores a file only if it still holds exactly what Twins wrote.
  In a settings file you changed after the apply (`config.toml`, `hooks.json`, `settings.json`, `.claude.json`)
  it takes out only what Twins added; the text before that is saved in the backup folder.
  An MCP server that you changed stays, and the file is listed as kept too. A server that the apply changed or
  removed goes back to its earlier entry. For this the backup folder also holds these files as Twins wrote them. A backup of an earlier Twins
  has no such copies, so a changed settings file is only kept.
  Any other changed file is kept and listed, and the exit code is 1. A bridge stays while a kept file names it,
  and the limit of a skill stays with an adapter you changed.
  The backup is still marked done, so the next `twins rollback` goes to the older apply;
  `twins rollback --backup <dir>` reaches this one again.
- `--apply` stops, and writes nothing more, when a file changed after the preview step read it.
  The error names the backup folder to roll back.

## Not migrated

Twins never grants a permission and never changes sandbox, approval policy or trust settings. The only limits it
writes are those of an MCP server or a skill (see Guarantees).
The report lists these items of the source as `not migrated`:

- Claude: every `permissions` rule (`allow`, `deny`, `ask`, and the other keys) in user and project settings.
- Codex: `approval_policy`, `sandbox_mode`, `sandbox_workspace_write`, `default_permissions`,
  `[permissions.*]`, project `trust_level`, command rules in `~/.codex/rules`, and
  per-tool `approval_mode` of MCP servers.
- MCP keys with no equivalent (for example HTTP `headers`, `startup_timeout_sec`), and
  project-scoped Claude MCP servers.
- Codex-managed skills under `~/.codex/skills`, and MCP servers disabled in Codex (`enabled = false`).
- Claude agents (`~/.claude/agents`), plugin commands, project commands (`.claude/commands`),
  and nested commands (`~/.claude/commands/<folder>/<name>.md`). The report lists each file.
- Claude hook events other than the nine bridged ones (SessionStart, PreToolUse, PostToolUse,
  UserPromptSubmit, SessionEnd, Stop, SubagentStart, SubagentStop, PreCompact), for example
  `Notification`. Hooks on those events do not run in Codex; the report names them.
- `@path` imports inside `CLAUDE.md`. Codex reads them as plain text and does not load the file.

Other limits:

- Codex may ask you to review the new hooks. Twins does not change hook trust.
- Project hooks of the other tool run only in projects that Codex trusts.
- When a Claude hook rewrites a command that reads a rule or a `SKILL.md`, the bridge counts the file as read,
  whatever the new command prints. When Codex does not give the exit code of a command, a failed read counts too.
- A Codex hook that rewrites a command (`updatedInput`) is not applied in Claude.
- Claude Code rewrites `~/.claude.json` often, so a rollback often meets a changed file:
  it will  take out only the servers that Twins added and that you did not change.
- The Claude-to-Codex bridge keeps per-session rule-read state in `~/.twins/state/`.

## Development

```sh
python3 -m unittest discover -s tests
scripts/check-sensitive.sh   # run before every push
```

`check-sensitive.sh` scans the working tree, every commit and every commit message.
It checks built-in classes (user paths, emails, tokens, private keys, local proxy URLs),
your home folder, login and git identity, and your own words from
`~/.config/twins/sensitive-patterns.txt` (one extended regex per line, outside the repository).

## License

[MIT](LICENSE).
