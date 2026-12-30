import json
import os
from pathlib import Path
import shutil
from unittest import mock

from helpers import HomeTestCase, build_claude, build_codex, write

FIXED = "0123456789abcdef"


def get_mode(path):
    return path.stat().st_mode & 0o777


def find_temporaries(home):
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
        expected = [
            ".codex/AGENTS.md.twins-tmp",
            ".codex/config.toml.twins-tmp",
        ]
        self.assertEqual(find_temporaries(self.home), expected)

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

    def test_an_error_before_the_temporary_exists_keeps_a_foreign_file_of_that_name(self):
        # Arrange
        taken = write(self.home / f".codex/config.toml.{FIXED}.twins-tmp", "of another run")
        real_open = os.open

        def fail_on_temporary(path, *rest, **options):
            if str(path).endswith(".twins-tmp"):
                raise OSError("no more handles")
            return real_open(path, *rest, **options)

        # Act
        with mock.patch("secrets.token_hex", return_value=FIXED), mock.patch("os.open", fail_on_temporary):
            code, _ = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn("no more handles", self.last_stderr)
        self.assertEqual(taken.read_text(), "of another run")

    def test_a_failed_write_of_the_content_leaves_no_temporary(self):
        # Arrange
        def fail(descriptor, mode):
            os.close(descriptor)
            raise OSError("disk full")

        # Act
        with mock.patch("twins.backup.open", fail, create=True):
            code, _ = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(code, 1)
        self.assertIn("disk full", self.last_stderr)
        self.assertEqual(find_temporaries(self.home), [])

    def test_a_failed_replacement_of_a_link_or_a_file_leaves_no_temporary(self):
        # Arrange
        replace = os.replace
        failing = (
            "AGENTS.md",
            "config.toml",
        )
        for name in failing:
            def fail_on_name(source, target, name=name):
                if Path(target).name == name:
                    raise OSError(f"disk trouble at {name}")
                replace(source, target)

            with self.subTest(name):
                # Act
                with mock.patch("twins.backup.os.replace", fail_on_name):
                    code, _ = self.twins("migrate", "claude-to-codex", "--apply")

                # Assert
                self.assertEqual(code, 1)
                self.assertIn(f"disk trouble at {name}", self.last_stderr)
                self.assertEqual(find_temporaries(self.home), [])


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
        self.assertEqual(get_mode(config), 0o600)
        self.assertEqual(get_mode(self.home / ".codex/hooks.json"), 0o644)

    def test_a_new_claude_state_file_is_readable_by_its_owner_only(self):
        # Arrange
        build_codex(self.home)

        # Act
        code, _ = self.twins("migrate", "codex-to-claude", "--apply")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        state = self.home / ".claude.json"
        self.assertEqual(json.loads(state.read_text())["mcpServers"]["search"]["env"]["MODE"], "fast")
        self.assertEqual(get_mode(state), 0o600)

    def test_a_backup_folder_is_open_to_its_owner_only(self):
        # Arrange
        build_claude(self.home)

        # Act
        _, report = self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertEqual(get_mode(Path(report["backup"])), 0o700)

    def test_the_preview_names_an_existing_private_file_only_when_others_can_access_it(self):
        # Arrange
        build_claude(self.home)
        config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')
        expected = {
            0o644: True,
            0o620: True,
            0o600: False,
        }
        for mode, named in expected.items():
            with self.subTest(oct(mode)):
                os.chmod(config, mode)

                # Act
                _, report = self.twins("migrate", "claude-to-codex")

                # Assert
                self.assertEqual(any("chmod 600" in note for note in report["notes"]), named)

    def test_an_existing_config_keeps_its_mode(self):
        # Arrange
        build_claude(self.home)
        config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')
        os.chmod(config, 0o640)

        # Act
        self.twins("migrate", "claude-to-codex", "--apply")

        # Assert
        self.assertIn("TOKEN_NAME", config.read_text())
        self.assertEqual(get_mode(config), 0o640)

    def test_the_content_of_a_closed_file_is_never_open_before_its_mode_is_set(self):
        # Arrange
        build_claude(self.home)
        config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')
        hooks = write(self.home / ".codex/hooks.json", "{}\n")
        os.chmod(config, 0o600)
        os.chmod(hooks, 0o600)
        seen = set()
        copymode, copystat = shutil.copymode, shutil.copystat

        def watched_copymode(source, target, **options):
            seen.add(("apply", Path(source).name, get_mode(Path(target))))
            return copymode(source, target, **options)

        def watched_copystat(source, target, **options):
            if str(target).endswith(".twins-tmp"):
                seen.add(("rollback", Path(target).name.split(".")[0], get_mode(Path(target))))
            return copystat(source, target, **options)

        # Act
        with mock.patch("shutil.copymode", watched_copymode), mock.patch("shutil.copystat", watched_copystat):
            self.twins("migrate", "claude-to-codex", "--apply")
            self.twins("rollback")

        # Assert
        expected = {
            ("apply", "config.toml", 0o600),
            ("apply", "hooks.json", 0o600),
            ("rollback", "config", 0o600),
            ("rollback", "hooks", 0o600),
        }
        self.assertEqual(seen, expected)

    def test_rollback_works_when_the_umask_takes_the_write_bit_of_the_owner(self):
        # Arrange
        build_claude(self.home)
        config = write(self.home / ".codex/config.toml", 'model = "example-model"\n')
        self.twins("migrate", "claude-to-codex", "--apply")
        os.umask(0o277)

        # Act
        code, _ = self.twins("rollback")

        # Assert
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(config.read_text(), 'model = "example-model"\n')
        self.assertEqual(get_mode(config), 0o644)
