import json
import os
from pathlib import Path

from helpers import HomeTestCase, build_claude, snapshot, write

from twins.backup import ApplyError, apply
from twins.claude_to_codex import plan_claude_to_codex


class ApplyErrorTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        build_claude(self.home)
        self.config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')

    def test_leftover_temporaries_from_a_crashed_run_do_not_block_apply_or_rollback(self):
        # Arrange
        guidance = self.home / ".codex/AGENTS.md"
        write(self.home / ".codex/AGENTS.md.twins-tmp", "left by a crash")
        write(self.home / ".codex/config.toml.twins-tmp", "left by a crash")

        # Act
        applied, _ = self.twins("migrate", "claude-to-codex", "--apply")
        write(self.home / ".codex/config.toml.twins-tmp", "left by a crash")
        rolled_back, _ = self.twins("rollback")

        # Assert
        self.assertEqual(applied, 0, self.last_stderr)
        self.assertEqual(rolled_back, 0, self.last_stderr)
        self.assertFalse(guidance.is_symlink())
        self.assertEqual(self.config.read_text(), 'model = "example-model"\n')

    def test_a_file_changed_after_the_plan_is_not_written(self):
        # Arrange
        plan = plan_claude_to_codex(self.home)
        self.config.write_text('model = "changed-by-someone"\n')

        # Act
        with self.assertRaises(ApplyError) as raised:
            apply(plan, self.home)

        # Assert
        self.assertIn("changed after the plan was made", str(raised.exception))
        self.assertTrue((raised.exception.backup / "manifest.json").is_file())
        self.assertEqual(self.config.read_text(), 'model = "changed-by-someone"\n')

    def test_a_write_error_after_the_backup_exists_names_the_backup(self):
        # Arrange
        codex = self.home / ".codex"
        before = snapshot(self.home)
        os.chmod(codex, 0o500)

        # Act
        try:
            code, report = self.twins("migrate", "claude-to-codex", "--apply")
        finally:
            os.chmod(codex, 0o700)

        # Assert
        self.assertEqual(code, 1)
        self.assertIsNone(report)
        self.assertIn("twins rollback --backup", self.last_stderr)
        self.assertEqual(self.twins("rollback")[0], 0, self.last_stderr)
        self.assertEqual(snapshot(self.home), before)

    def test_a_corrupt_manifest_stops_rollback_with_a_message(self):
        # Arrange
        _, report = self.twins("migrate", "claude-to-codex", "--apply")
        (Path(report["backup"]) / "manifest.json").write_text("{ broken")

        # Act
        code, result = self.twins("rollback")

        # Assert
        self.assertEqual(code, 2)
        self.assertIsNone(result)
        self.assertIn("rollback stopped", self.last_stderr)
        self.assertNotIn("Traceback", self.last_stderr)

    def test_after_a_rollback_that_kept_files_the_next_rollback_reaches_the_older_apply(self):
        # Arrange
        _, first = self.twins("migrate", "claude-to-codex", "--apply")
        write(self.home / ".claude/skills/extra/SKILL.md", "---\nname: extra\ndescription: Extra\n---\n")
        _, second = self.twins("migrate", "claude-to-codex", "--apply")
        extra = self.home / ".agents/skills/extra/SKILL.md"
        extra.write_text(extra.read_text() + "Edited by the user.\n")

        # Act
        _, kept = self.twins("rollback")
        _, older = self.twins("rollback")

        # Assert
        self.assertEqual(kept["backup"], second["backup"])
        self.assertEqual(kept["kept"], [str(extra)])
        self.assertEqual(older["backup"], first["backup"])
        self.assertFalse((self.home / ".codex/AGENTS.md").is_symlink())
        self.assertEqual(json.loads((Path(second["backup"]) / "rolled-back.json").read_text())["kept"], [str(extra)])
