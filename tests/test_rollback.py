import json
import os
from pathlib import Path
import tomllib

from helpers import HomeTestCase, build_claude, snapshot, write


class RollbackTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        build_claude(self.home)
        write(self.home / ".codex/config.toml", 'model = "example-model"\n')
        write(self.home / ".codex/hooks.json", json.dumps({"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "true"}]}]}}))

    def manifest(self, backup):
        return json.loads((Path(backup) / "manifest.json").read_text())

    def test_every_touched_file_equals_its_backup_and_every_created_file_is_gone(self):
        # Arrange
        before = snapshot(self.home)
        _, report = self.twins("migrate", "claude-to-codex", "--apply")
        entries = self.manifest(report["backup"])["entries"]

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0)
        self.assertEqual(snapshot(self.home), before)
        for entry in entries:
            with self.subTest(path=entry["path"]):
                path = Path(entry["path"])
                if entry["created"]:
                    self.assertFalse(path.exists() or path.is_symlink())
                else:
                    self.assertEqual(path.read_bytes(), Path(entry["backup"]).read_bytes())
        self.assertEqual(len(result["restored"]) + len(result["removed"]), len(entries))
        self.assertTrue((Path(report["backup"]) / "rolled-back.json").is_file())

    def test_a_file_edited_after_apply_is_kept_and_reported(self):
        # Arrange
        before = snapshot(self.home)
        self.twins("migrate", "claude-to-codex", "--apply")
        config = self.home / ".codex/config.toml"
        edited = config.read_text() + 'model_reasoning_effort = "high"\n'
        config.write_text(edited)

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(result["kept"], [str(config)])
        self.assertEqual(result["cleaned"], [str(config)])
        servers = tomllib.loads(config.read_text())["mcp_servers"]
        self.assertEqual(" ".join(servers), "docs")
        self.assertEqual(servers["docs"]["model_reasoning_effort"], "high")
        after = snapshot(self.home)
        after.pop(".codex/config.toml")
        before.pop(".codex/config.toml")
        self.assertEqual(after, before)

    def test_a_repeated_rollback_after_a_kept_file_changes_nothing_else(self):
        # Arrange
        _, report = self.twins("migrate", "claude-to-codex", "--apply")
        (self.home / ".codex/hooks.json").write_text("{}\n")
        self.twins("rollback")
        between = snapshot(self.home)

        # Act
        code, result = self.twins("rollback", "--backup", report["backup"])

        # Assert
        self.assertEqual(code, 1)
        self.assertEqual(result["restored"] + result["removed"], [])
        self.assertEqual(snapshot(self.home), between)

    def test_a_link_replaced_by_the_user_is_kept(self):
        # Arrange
        self.twins("migrate", "claude-to-codex", "--apply")
        guidance = self.home / ".codex/AGENTS.md"
        guidance.unlink()
        guidance.write_text("Written by the user.\n")

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn(str(guidance), result["kept"])
        self.assertEqual(guidance.read_text(), "Written by the user.\n")

    def test_rollback_without_a_backup_says_so(self):
        # Arrange
        before = snapshot(self.home)

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 2)
        self.assertIsNone(result)
        self.assertIn("No backup", self.last_stderr)
        self.assertEqual(snapshot(self.home), before)

    def test_a_restored_file_keeps_its_mode(self):
        # Arrange
        settings = self.home / ".codex/hooks.json"
        os.chmod(settings, 0o600)
        self.twins("migrate", "claude-to-codex", "--apply")

        # Act
        self.twins("rollback")

        # Assert
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
