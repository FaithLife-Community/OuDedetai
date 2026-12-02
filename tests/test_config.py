import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ou_dedetai.config import get_wine_user


class TestGetWineUser(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prefix = Path(self.tmp.name)
        self.users = self.prefix / "drive_c" / "users"

    def tearDown(self):
        self.tmp.cleanup()

    def make_users(self, *names: str):
        for name in names:
            (self.users / name).mkdir(parents=True)

    def test_no_users_dir(self):
        self.assertIsNone(get_wine_user(str(self.prefix)))

    @patch("ou_dedetai.config.getpass.getuser", return_value="ll")
    def test_prefers_current_user_over_default(self, _):
        self.make_users("Default", "ll", "Public")
        self.assertEqual(get_wine_user(str(self.prefix)), "ll")

    @patch("ou_dedetai.config.getpass.getuser", return_value="someoneelse")
    def test_skips_template_profiles(self, _):
        self.make_users("Default", "Public", "wineuser")
        self.assertEqual(get_wine_user(str(self.prefix)), "wineuser")

    @patch("ou_dedetai.config.getpass.getuser", return_value="someoneelse")
    def test_only_template_profiles(self, _):
        self.make_users("Default", "Public")
        self.assertIsNone(get_wine_user(str(self.prefix)))
