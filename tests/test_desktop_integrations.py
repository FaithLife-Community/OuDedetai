import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ou_dedetai import desktop_integrations as di
from ou_dedetai import constants, network


if __name__ == "__main__":
    unittest.main()


class TestUpdates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "logos-plasma"
        self.env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": self.tmp.name, "XDG_CURRENT_DESKTOP": "KDE"})
        self.env.start()
        self.app = mock.Mock()
        self.app.conf._network._repo_version.return_value = network.SoftwareReleaseInfo("v0.5.2", "u")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def install(self, version=None):
        self.data.mkdir(parents=True)
        (self.data / "logos_plasma.py").touch()
        if version:
            (self.data / "VERSION").write_text(f"{version}\n")

    def test_not_installed_means_no_update(self):
        self.assertIsNone(di.installed_version())
        self.assertIsNone(di.update_available(self.app))
        self.app.conf._network._repo_version.assert_not_called()

    def test_newer_release_offered_from_the_cached_lookup(self):
        self.install("0.5.1")
        with mock.patch.object(network, "is_offline", return_value=False):
            self.assertEqual(di.update_available(self.app), "0.5.2")
        self.app.conf._network._repo_version.assert_called_once_with(
            constants.DESKTOP_INTEGRATIONS_REPOSITORY, tag="latest")

    def test_up_to_date(self):
        self.install("0.5.2")
        with mock.patch.object(network, "is_offline", return_value=False):
            self.assertIsNone(di.update_available(self.app))

    def test_install_without_a_recorded_version_counts_as_older(self):
        self.install()
        self.assertEqual(di.installed_version(), "0")
        with mock.patch.object(network, "is_offline", return_value=False):
            self.assertEqual(di.update_available(self.app), "0.5.2")

    def test_offline_never_looks(self):
        self.install("0.5.1")
        with mock.patch.object(network, "is_offline", return_value=True):
            self.assertIsNone(di.update_available(self.app))
        self.app.conf._network._repo_version.assert_not_called()

    def test_tui_notices_an_update(self):
        self.install("0.5.1")
        with mock.patch.object(di, "should_offer", return_value=False), \
                mock.patch.object(network, "is_offline", return_value=False):
            di.offer_or_notice_update(self.app)
        self.assertIn("0.5.2", self.app.status.call_args[0][0])


