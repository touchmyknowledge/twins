import os
import shutil
import subprocess

from helpers import REPO, HomeTestCase, git_init, write

HOME_PATH = "/" + "home/someone/project"
USERS_PATH = "/" + "Users/someone/x"
GIT = ["git", "-c", "user.name=tester", "-c", "user.email=tester@example.invalid"]


class CheckSensitiveTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.repo = git_init(self.home.parent / "repo")
        (self.repo / "scripts").mkdir()
        shutil.copy2(REPO / "scripts/check-sensitive.sh", self.repo / "scripts/check-sensitive.sh")
        self.patterns = write(self.home.parent / "patterns.txt", "# none\n")
        write(self.repo / "README.md", "Clean text.\n")

    def check(self):
        env = dict(os.environ, HOME=str(self.home), TWINS_SENSITIVE_FILE=str(self.patterns),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        return subprocess.run(["bash", str(self.repo / "scripts/check-sensitive.sh")],
                              capture_output=True, text=True, env=env, timeout=60)

    def commit(self, message):
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run([*GIT, "-C", str(self.repo), "commit", "-q", "-m", message], check=True)

    def test_a_clean_tree_has_zero_hits(self):
        # Arrange
        self.commit("first")

        # Act
        result = self.check()

        # Assert
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0 hits", result.stdout)

    def test_a_home_path_in_the_tree_is_a_hit(self):
        # Arrange
        write(self.repo / "notes.txt", f"see {HOME_PATH}\n")

        # Act
        result = self.check()

        # Assert
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"notes.txt:1:see {HOME_PATH}", result.stdout)

    def test_a_hit_beside_an_allowed_value_on_the_same_line_is_still_a_hit(self):
        # Arrange
        write(self.repo / "fixture.txt", f"mail fixture@example.invalid from {USERS_PATH}\n")

        # Act
        result = self.check()

        # Assert
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("fixture.txt:1:", result.stdout)

    def test_a_personal_word_in_a_deleted_file_is_found_in_history(self):
        # Arrange
        self.patterns.write_text("secretproject\n")
        write(self.repo / "leak.txt", "about secretproject\n")
        self.commit("add")
        (self.repo / "leak.txt").unlink()
        self.commit("remove")

        # Act
        result = self.check()

        # Assert
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(":leak.txt:1:about secretproject", result.stdout)

    def test_a_bad_pattern_file_stops_the_check_with_exit_two(self):
        # Arrange
        self.patterns.write_text("(unclosed\n")

        # Act
        result = self.check()

        # Assert
        self.assertEqual(result.returncode, 2)
        self.assertIn("could not run", result.stderr)
        self.assertNotIn("0 hits", result.stdout)
