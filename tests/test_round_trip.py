import json
from pathlib import Path
import re

from helpers import HomeTestCase, build_claude, build_codex, snapshot, write

from twins.skills import is_adapter

DIRECTIONS = ("claude-to-codex", "codex-to-claude")


class RoundTripTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        build_claude(self.home)
        (self.home / ".claude/CLAUDE.md").unlink()
        build_codex(self.home)

    def assert_no_loop(self):
        for root in (self.home / ".claude/skills", self.home / ".agents/skills"):
            for adapter in root.glob("*/SKILL.md"):
                if not is_adapter(adapter):
                    continue
                source = re.search(r"^Read `(.+?)`", adapter.read_text(errors="replace"), re.M).group(1)
                with self.subTest(adapter=str(adapter)):
                    self.assertFalse(is_adapter(Path(source)),
                                     f"{adapter} points at another adapter {source}")
        codex_hooks = json.dumps(json.loads((self.home / ".codex/hooks.json").read_text()))
        claude_hooks = json.dumps(json.loads((self.home / ".claude/settings.json").read_text())["hooks"])
        self.assertNotIn("reverse_bridge.py", codex_hooks)
        self.assertNotIn("/.codex/twins/bridge.py", claude_hooks)

    def test_either_order_ends_without_an_adapter_or_bridge_pointing_back(self):
        for order in (DIRECTIONS, tuple(reversed(DIRECTIONS))):
            with self.subTest(order=order):
                # Arrange
                self.tearDown()
                self.setUp()

                # Act
                runs = [self.twins("migrate", direction, "--apply") for direction in order]

                # Assert
                self.assertEqual([code for code, _ in runs], [0, 0])
                self.assertEqual([report["conflicts"] for _, report in runs], [[], []])
                self.assert_no_loop()

    def test_instructions_link_one_way_only(self):
        # Arrange
        write(self.home / ".claude/CLAUDE.md", "Shared instructions from Claude.\n")
        (self.home / ".codex/AGENTS.md").unlink()

        # Act
        self.twins("migrate", "claude-to-codex", "--apply")
        _, report = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertFalse((self.home / ".claude/CLAUDE.md").is_symlink())
        self.assertTrue((self.home / ".codex/AGENTS.md").is_symlink())
        self.assertEqual(report["conflicts"], [])

    def test_servers_written_by_twins_are_not_copied_back(self):
        # Arrange
        self.twins("migrate", "claude-to-codex", "--apply")

        # Act
        self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        servers = json.loads((self.home / ".claude.json").read_text())["mcpServers"]
        self.assertEqual(sorted(servers), ["docs", "files", "search"])
        self.assertEqual(servers["files"]["command"], "files-server")

    def test_rolling_back_both_directions_restores_the_start(self):
        # Arrange
        before = snapshot(self.home)
        self.twins("migrate", "claude-to-codex", "--apply")
        self.twins("migrate", "codex-to-claude", "--apply")

        # Act
        codes = [self.twins("rollback")[0], self.twins("rollback")[0]]

        # Assert
        self.assertEqual(codes, [0, 0])
        self.assertEqual(snapshot(self.home), before)
