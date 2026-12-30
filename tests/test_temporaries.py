import json
import os
from pathlib import Path
import shutil
from unittest import mock

from helpers import HomeTestCase, build_claude, build_codex, write

FIXED = "0123456789abcdef"


def mode_of(path):
    return path.stat().st_mode & 0o777


def temporaries(home):
    return sorted(str(path.relative_to(home)) for path in home.rglob("*twins-tmp*"))


class ForeignNeighbourTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        build_claude(self.home)
        self.config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')

    def test_a_file_and_a_link_beside_the_target_survive_apply_and_rollback(self):
        # Arrange
        file = write(self.home / ".codex/config.toml.twins-tmp", "written by the user")
        link = self.home / ".codex/AGENTS.md.twins-tmp"
        link.symlink_to("somewhere-else")

        # Act
        applied, _ = self.twins("migrate", "claude-to-codex", "--apply")
        after_apply = (file.read_text(), os.readlink(link))
        rolled_back, _ = self.twins("rollback")

        # Assert
        self.assertEqual((applied, rolled_back), (0, 0), self.last_stderr)
        self.assertEqual(after_apply, ("written by the user", "somewhere-else"))
        self.assertEqual((file.read_text(), os.readlink(link)), after_apply)
        self.assertEqual(temporaries(self.home), [".codex/AGENTS.md.twins-tmp", ".codex/config.toml.twins-tmp"])

    def test_a_taken_temporary_name_stops_apply_and_keeps_its_owner(self):
        # Arrange
        taken = write(self.home / f".codex/config.toml.{FIXED}.twins-tmp", "of another run")

        # Act
        with mock.patch("secrets.token_hex", return_value=FIXED):
            code, _ = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn("FileExistsError", self.last_stderr)
        self.assertEqual(taken.read_text(), "of another run")
        self.assertEqual(self.config.read_text(), 'model = "example-model"\n')

    def test_a_failed_replacement_leaves_no_temporary(self):
        # Act
        with mock.patch("twins.backup.os.replace", side_effect=OSError("disk trouble")):
            code, _ = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn("disk trouble", self.last_stderr)
        self.assertEqual(temporaries(self.home), [])


class ModeTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.umask, os.umask(0o022))

    def test_a_new_codex_config_is_readable_by_its_owner_only(self):
        # Arrange
        build_claude(self.home)

        # Act
        code, _ = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        config = self.home / ".codex/config.toml"
        self.assertIn("TOKEN_NAME", config.read_text())
        self.assertEqual(mode_of(config), 0o600)
        self.assertEqual(mode_of(self.home / ".codex/hooks.json"), 0o644)

    def test_a_new_claude_state_file_is_readable_by_its_owner_only(self):
        # Arrange
        build_codex(self.home)

        # Act
        code, _ = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        state = self.home / ".claude.json"
        self.assertEqual(json.loads(state.read_text())["mcpServers"]["search"]["env"], {"MODE": "fast"})
        self.assertEqual(mode_of(state), 0o600)

    def test_a_backup_folder_is_open_to_its_owner_only(self):
        # Arrange
        build_claude(self.home)

        # Act
        _, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(mode_of(Path(report["backup"])), 0o700)

    def test_an_existing_config_keeps_its_mode(self):
        # Arrange
        build_claude(self.home)
        config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')
        os.chmod(config, 0o640)

        # Act
        self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertIn("TOKEN_NAME", config.read_text())
        self.assertEqual(mode_of(config), 0o640)

    def test_the_content_of_a_private_file_is_never_open_before_its_mode_is_set(self):
        # Arrange
        build_claude(self.home)
        config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')
        os.chmod(config, 0o600)
        seen = []
        copymode, copyfile = shutil.copymode, shutil.copyfile

        def watched_copymode(source, target, **options):
            seen.append(("apply", mode_of(Path(target))))
            return copymode(source, target, **options)

        def watched_copyfile(source, target, **options):
            result = copyfile(source, target, **options)
            if str(target).endswith(".twins-tmp"):
                seen.append(("rollback", mode_of(Path(target))))
            return result

        # Act
        with mock.patch("shutil.copymode", watched_copymode), mock.patch("shutil.copyfile", watched_copyfile):
            self.twins("migrate", "claude-to-codex", "--apply")
            self.twins("rollback")

        # Assert
        self.assertEqual(set(seen), {("apply", 0o600), ("rollback", 0o600)})
