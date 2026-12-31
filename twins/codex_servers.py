"""Plan the MCP servers of Claude for the Codex config, one server at a time."""

from pathlib import Path

from twins import access, mcp
from twins.plan import read_json


MANAGED_SETTINGS = (
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
    Path("/etc/claude-code/managed-settings.json"),
)


def find_common(server):
    return mcp.without_empty_env({key: value for key, value in server.items() if key in mcp.COMMON})


def find_variables(server):
    return {*server.get("env", {}), *(str(name) for name in server.get("env_vars", []))}


def has_limits(server, limits):
    return all(server.get(key) == value for key, value in limits.items())


class CodexServers:
    def __init__(
        self,
        plan,
        settings,
        config,
        text,
    ):
        self.plan = plan
        self.settings = settings
        self.existing = config.get("mcp_servers", {})
        self.never_asks = config.get("approval_policy") == "never"
        self.text, self.managed, self.orphans = mcp.find_managed(text)

    def get_text(self, home):
        """The Codex config with the servers of `~/.claude.json`."""
        for name in self.orphans:
            if self.is_of_user(name):
                self.note(name, "its table does not follow its Twins tag; Twins takes the server as yours.")
        state = home / ".claude.json"
        source = read_json(state, None)
        if any(path.exists() for path in MANAGED_SETTINGS):
            self.plan.note("Claude has managed settings on this machine. Twins does not read them: compare their lists of MCP "
                           "servers and their deny rules with Codex by hand.")
        if source is not None:
            self.migrate(source.get("mcpServers", {}), source.get("projects", {}))
        elif self.managed:
            self.plan.note(f"No {state}; the MCP servers of an earlier run are kept.")
        return self.text

    def note(self, name, text):
        self.plan.note(f"MCP server {name}: {text}")

    def is_of_user(self, name):
        return name in self.existing and name not in self.managed

    def migrate(self, servers, projects):
        reached = False
        for name, server in servers.items():
            refusal = access.find_refusal(
                self.settings,
                name,
                server,
            ) if isinstance(server, dict) else None
            if refusal is not None:
                self.refuse(name, refusal)
                continue
            reached = True
            self.note_projects(name, projects)
            self.migrate_server(name, server)
        for name in self.managed:
            if name not in servers:
                self.remove(name, "Claude no longer has it")
        if reached and self.never_asks:
            self.plan.note("Codex has approval_policy \"never\": it refuses a tool of an MCP server that it would have to "
                           "ask about.")
        for location, values in projects.items():
            if isinstance(values, dict) and values.get("mcpServers"):
                self.plan.skip(f"MCP servers of project {location}", "project-scoped servers are not migrated")

    def refuse(self, name, reason):
        self.plan.skip(f"MCP server {name}", f"{reason}; not migrated")
        if name in self.managed:
            self.remove(name, reason)
        elif name in self.existing:
            self.plan.conflict(f"MCP server {name}",
                               "Codex has its own server with this name, which Claude does not allow; kept")

    def remove(self, name, reason):
        self.text = mcp.without_managed(self.text, name)
        self.note(name, f"removed from Codex, because {reason}.")

    def note_projects(self, name, projects):
        folders = access.find_projects_without(projects, name)
        if folders:
            self.note(name, f"disabled in Claude for {', '.join(folders)}; Codex starts it there too. To stop it, set "
                            "`enabled = false` for it in the `.codex/config.toml` of the project.")

    def migrate_server(self, name, server):
        entry, unknown = mcp.claude_to_codex(server)
        if entry is None:
            self.stop(name, "; ".join(unknown) + "; not migrated")
            return
        for key in unknown:
            self.plan.skip(f"MCP server {name}: {key}", "no Codex equivalent")
        if self.is_of_user(name):
            self.compare_with_own(name, entry)
        elif name in self.managed:
            self.update(name, entry)
        else:
            self.add(name, entry)

    def compare_with_own(self, name, entry):
        own = self.existing[name]
        if find_common(own) != entry:
            self.plan.conflict(f"MCP server {name}", "Codex already has a different server with this name; kept")
        elif not has_limits(own, access.get_limits(self.settings, name, own)):
            self.plan.conflict(f"MCP server {name}", "Codex already has this server without the limits of Claude; kept")
        else:
            self.note_approved(name)
            self.plan.in_place.add(f"mcp:{name}")

    def note_approved(self, name):
        approved = access.find_approved_tools(self.settings, name, self.existing[name])
        if approved:
            self.note(name, f"Claude asks about it, but you approved these tools in Codex: {', '.join(approved)}.")

    def set_limits(self, name):
        """Write the limits of today; everything else of the server stays."""
        limits = access.get_limits_to_write(self.settings, name, self.existing[name])
        if has_limits(self.existing[name], limits):
            return False
        self.text = mcp.create_config_with_limits(self.text, name, limits)
        return True

    def stop(self, name, reason):
        """The server cannot be converted: say why, and keep the entry of an earlier run with the limits of today."""
        self.plan.skip(f"MCP server {name}", reason)
        if name in self.managed:
            self.note(name, "the entry of an earlier run is kept; it can be out of date.")
            self.set_limits(name)

    def update(self, name, entry):
        current = self.existing[name]
        self.note_approved(name)
        extra = access.find_extra_limits(self.settings, name, current)
        if extra:
            self.note(name, f"these limits stay in Codex, no rule of Claude asks for them now: {', '.join(extra)}.")
        if find_common(current) == entry:
            if not self.set_limits(name):
                self.plan.in_place.add(f"mcp:{name}")
            return
        table = self.create_table(name, entry)
        if table is None:
            return
        self.text = mcp.create_config_with_server(self.text, name, table)
        dropped = sorted(set(current) - mcp.COMMON - {"tools", *access.LIMIT_KEYS})
        dropped += [f"env.{key}" for key in sorted(find_variables(current) - find_variables(entry))]
        if dropped:
            self.note(name, f"written from Claude again; no longer in Codex: {', '.join(dropped)}.")

    def add(self, name, entry):
        table = self.create_table(name, entry)
        if table is not None:
            self.text = self.text.rstrip("\n") + ("\n\n" if self.text.strip() else "") + table

    def create_table(self, name, entry):
        if mcp.find_copied_env(entry) and not self.plan.copies_env:
            self.stop(name, mcp.get_copy_refusal(entry))
            return None
        limits = access.get_limits_to_write(self.settings, name, self.existing.get(name, {}))
        try:
            return mcp.toml_table(name, dict(entry, **limits))
        except ValueError as error:
            self.stop(name, str(error))
            return None
