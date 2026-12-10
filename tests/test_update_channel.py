"""Releases / Prereleases: one choice for Ou Dedetai and Wine updates."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ou_dedetai import config, constants, installer, network, utils


RELEASE = "4.0.0-beta.17"
TEST_BUILD = "4.0.0-beta.17.dev202612101400+abc1234"


def make_conf(app_channel=None, wine_channel=None):
    """A Config with only the saved settings: the channel properties need nothing else."""
    conf = config.Config.__new__(config.Config)
    conf._raw = config.PersistentConfiguration()
    conf._raw.app_release_channel = app_channel
    conf._raw.wine_release_channel = wine_channel
    conf._write = mock.Mock()
    return conf


class TestDefault(unittest.TestCase):
    """Until the user chooses, a release follows Releases and a test build Prereleases."""

    def channels(self, conf):
        return conf.app_release_channel, conf.wine_release_channel

    def test_a_release_follows_releases_until_the_user_chooses(self):
        with mock.patch.object(constants, "LLI_CURRENT_VERSION", RELEASE):
            self.assertEqual(self.channels(make_conf()), ("stable", "stable"))

    def test_a_test_build_follows_prereleases_until_the_user_chooses(self):
        with mock.patch.object(constants, "LLI_CURRENT_VERSION", TEST_BUILD):
            self.assertEqual(self.channels(make_conf()), ("dev", "dev"))

    def test_the_users_choice_sticks(self):
        with mock.patch.object(constants, "LLI_CURRENT_VERSION", TEST_BUILD):
            self.assertEqual(self.channels(make_conf("stable")), ("stable", "stable"))
        with mock.patch.object(constants, "LLI_CURRENT_VERSION", RELEASE):
            self.assertEqual(self.channels(make_conf("dev")), ("dev", "dev"))

    def test_wine_set_apart_in_the_developer_options(self):
        with mock.patch.object(constants, "LLI_CURRENT_VERSION", RELEASE):
            self.assertEqual(self.channels(make_conf("dev", "stable")), ("dev", "stable"))

    def test_choosing_sets_both_and_remembers(self):
        conf = make_conf()
        self.assertFalse(conf.update_channel_chosen)
        conf.update_channel = "dev"
        self.assertEqual((conf._raw.app_release_channel, conf._raw.wine_release_channel), ("dev", "dev"))
        self.assertTrue(conf.update_channel_chosen)
        conf._write.assert_called_once()


class TestRunningATestBuild(unittest.TestCase):
    """Downloading a test build is choosing Prereleases: testers stay on test builds, even
    after a release, until they switch."""

    def remember(self, version, conf, config_file_exists=True):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "oudedetai.json"
            if config_file_exists:
                path.write_text("{}")
            with mock.patch.object(constants, "LLI_CURRENT_VERSION", version), \
                    mock.patch.object(config.LegacyConfiguration, "config_file_path", return_value=str(path)):
                conf._remember_test_build_choice()

    def test_running_a_test_build_saves_prereleases(self):
        conf = make_conf()
        self.remember(TEST_BUILD, conf)
        self.assertEqual((conf._raw.app_release_channel, conf._raw.wine_release_channel), ("dev", "dev"))
        conf._write.assert_called_once()
        with mock.patch.object(constants, "LLI_CURRENT_VERSION", RELEASE):
            self.assertEqual(conf.app_release_channel, "dev")  # still after installing a release

    def test_nothing_saved_before_there_is_a_config_file(self):
        conf = make_conf()
        self.remember(TEST_BUILD, conf, config_file_exists=False)
        self.assertEqual(conf._raw.app_release_channel, "dev")
        conf._write.assert_not_called()

    def test_a_release_saves_nothing(self):
        conf = make_conf()
        self.remember(RELEASE, conf)
        self.assertIsNone(conf._raw.app_release_channel)
        conf._write.assert_not_called()

    def test_an_earlier_choice_is_kept(self):
        conf = make_conf("stable", "dev")
        self.remember(TEST_BUILD, conf)
        self.assertEqual((conf._raw.app_release_channel, conf._raw.wine_release_channel), ("stable", "dev"))
        conf._write.assert_not_called()


class TestVersions(unittest.TestCase):
    def test_prerelease_channel_follows_oudedetai_prereleases(self):
        requests = network.NetworkRequests.__new__(network.NetworkRequests)
        with mock.patch.object(network.NetworkRequests, "_repo_version") as repo, \
                mock.patch("ou_dedetai.system.get_architecture", return_value=("x86_64", 64)):
            requests.app_latest_version("dev")
        self.assertEqual(repo.call_args.args[0], "FaithLife-Community/OuDedetai")
        self.assertEqual(repo.call_args.kwargs["tag"], "prerelease")

    def test_prereleases_channel_offers_the_newest_published_release_of_either_kind(self):
        import json
        def release(tag, prerelease, published, draft=False):
            return {"tag_name": tag, "prerelease": prerelease, "draft": draft, "published_at": published,
                    "assets": [{"name": "oudedetai-x86_64", "browser_download_url": tag}]}
        releases = [
            release("v4.0.0-beta.17.dev202612101400", True, "2026-12-10T14:00:00Z"),
            release("v4.0.0", False, "2026-12-20T10:00:00Z"),
            release("v4.0.1", False, None, draft=True),
        ]
        with mock.patch.object(network, "_net_get", return_value=json.dumps(releases).encode()):
            found = network._get_release_data("FaithLife-Community/OuDedetai", tag="prerelease",
                                              asset_name="oudedetai-x86_64")
        self.assertEqual(found.version, "4.0.0")  # the release, newer than the test build; never a draft

    def test_test_builds_sit_between_beta_16_and_beta_17(self):
        from packaging.version import Version
        self.assertLess(Version("4.0.0-beta.16"), Version(TEST_BUILD))
        self.assertLess(Version(TEST_BUILD), Version(RELEASE))

    def test_dated_test_builds_are_newer_than_dev9_and_in_order(self):
        # Testers already have dev1–dev9; dated builds must sort after them, by time.
        from packaging.version import Version
        self.assertLess(Version("4.0.0-beta.17.dev9"), Version("4.0.0-beta.17.dev202612032230+3478d24"))
        self.assertLess(Version("4.0.0-beta.17.dev202612032230+3478d24"), Version(TEST_BUILD))
        self.assertTrue(utils.is_newer_version(TEST_BUILD, "4.0.0-beta.17.dev9", strict=True))

    def test_version_read_from_a_binary_keeps_dev(self):
        with tempfile.TemporaryDirectory() as d:
            binary = Path(d) / "oudedetai"
            binary.write_text(f"#!/bin/sh\necho 'Ou Dedetai, {TEST_BUILD} by FaithLife Community'\n")
            # The +commit part is left out: it says what was built, not which is newer.
            self.assertEqual(utils.get_lli_release_version(binary), TEST_BUILD.split("+")[0])


class TestReplaceInstalled(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.launcher = self.dir / "oudedetai"
        self.launcher.write_text("old")
        self.running = self.dir / "Downloads-oudedetai"
        self.running.write_text("new")
        self.app = mock.Mock()
        self.app.conf._raw.install_dir = str(self.dir)
        self.app.conf.install_dir = str(self.dir)
        self.patches = [
            mock.patch.object(constants, "RUNMODE", "binary"),
            mock.patch.object(constants, "LLI_CURRENT_VERSION", TEST_BUILD),
            mock.patch.object(installer.sys, "executable", str(self.running)),
            mock.patch.object(installer, "create_launcher_shortcuts"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def replace(self, installed, approve=True):
        self.app.approve.return_value = approve
        with mock.patch.object(installer.utils, "get_lli_release_version", return_value=installed):
            return installer.offer_to_replace_installed(self.app)

    def test_newer_build_replaces_the_installed_copy_when_agreed(self):
        self.app.conf._is_test_build.return_value = True
        self.assertTrue(self.replace("4.0.0-beta.15"))
        self.assertEqual(self.launcher.read_text(), "new")
        installer.create_launcher_shortcuts.assert_called_once()
        self.assertEqual(self.app.conf.update_channel, "dev")  # choosing a test build is choosing Prereleases

    def test_a_release_leaves_the_update_channel_alone(self):
        self.app.conf._is_test_build.return_value = False
        self.app.conf.update_channel = "stable"
        with mock.patch.object(constants, "LLI_CURRENT_VERSION", RELEASE):
            self.assertTrue(self.replace("4.0.0-beta.15"))
        self.assertEqual(self.app.conf.update_channel, "stable")

    def test_declined(self):
        self.assertFalse(self.replace("4.0.0-beta.15", approve=False))
        self.assertEqual(self.launcher.read_text(), "old")

    def test_never_goes_back(self):
        self.assertFalse(self.replace(RELEASE))  # installed is newer than this test build
        self.app.approve.assert_not_called()
        self.assertEqual(self.launcher.read_text(), "old")

    def test_running_the_installed_copy_asks_nothing(self):
        with mock.patch.object(installer.sys, "executable", str(self.launcher)):
            self.assertFalse(self.replace("4.0.0-beta.15"))
        self.app.approve.assert_not_called()


class TestAppImageInstallsOnPrereleases(unittest.TestCase):
    """An install upgraded from beta 15 (Wine 10.8 AppImage) is offered the oinos tarball."""

    def conf(self, channel):
        conf = mock.Mock()
        conf.wine_binary = "/x/data/bin/wine-staging_10.8-x86_64.AppImage"
        conf.is_wine_binary_in_distribution = False
        conf.wine_release_channel = channel
        conf._wine_tarball_release.version = "11.22-oinos-pre-b1e3dff"
        conf.wine_download_file_name = "wine-staging_10.8-x86_64.AppImage"
        return conf

    def test_prereleases_recommend_oinos(self):
        self.assertEqual(config.Config.wine_recommended_version.fget(self.conf("dev")), "11.22")

    def test_releases_keep_the_appimage(self):
        self.assertEqual(config.Config.wine_recommended_version.fget(self.conf("stable")), "10.8")

    def test_update_moves_the_appimage_install_onto_the_tarball(self):
        app = mock.Mock()
        app.conf.wine_appimage_path = "/x/wine.AppImage"
        app.conf.wine_release_channel = "dev"
        with mock.patch.object(installer, "setup_wine"), mock.patch.object(installer, "_finish_wine_switch"), \
                mock.patch.object(installer, "_running_oinos", return_value=False):
            installer.update_to_latest_wine(app)
        self.assertEqual(app.conf.wine_binary, constants.WINE_RECOMMENDED_TARBALL_SIGIL)
        self.assertIsNone(app.conf.wine_appimage_path)
        app.conf.wine_release_channel = "stable"
        app.conf.wine_appimage_path = "/x/wine.AppImage"
        with mock.patch.object(installer, "setup_wine"), mock.patch.object(installer, "_finish_wine_switch"), \
                mock.patch.object(installer, "_running_oinos", return_value=False):
            installer.update_to_latest_wine(app)
        self.assertEqual(app.conf.wine_binary, constants.WINE_RECOMMENDED_APPIMAGE_SIGIL)


class TestFinishWineSwitch(unittest.TestCase):
    def test_applies_settings_and_says_logos_can_start(self):
        with tempfile.TemporaryDirectory() as prefix:
            (Path(prefix) / "system.reg").touch()
            app = mock.Mock()
            app.conf.wine_prefix = prefix
            app.conf.faithlife_product = "Logos"
            with mock.patch.object(installer, "apply_wine_config") as apply, \
                    mock.patch.object(installer.utils, "installed_wine_build_name",
                                      return_value="wine-custom_11.22_oinos-pre-b1e3dff-x86_64"):
                installer._finish_wine_switch(app)
        apply.assert_called_once_with(app)
        last = app.status.call_args
        self.assertIn("You can start Logos", last.args[0])
        self.assertEqual(last.args[1], 100)


class TestSavedSettingsSurviveLoading(unittest.TestCase):
    """Settings with a non-None default (Open the full view, offline mode, the update channel…)
    were reset to their default on every start by the environment override."""

    def test_saved_values_are_kept(self):
        import json
        import os
        saved = {"gui_full_view": True, "offline_mode": True,
                 "app_release_channel": "stable", "wine_release_channel": "stable",
                 "desktop_integrations_offered": True, "faithlife_product_release_channel": "beta"}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "oudedetai.json"
            path.write_text(json.dumps(saved))
            with mock.patch.dict(os.environ, {}, clear=False):
                loaded = config.PersistentConfiguration.load_from_path(str(path))
        for key, value in saved.items():
            self.assertEqual(getattr(loaded, key), value, key)


class TestRendererWhenMovingOntoOinos(unittest.TestCase):
    def run_finish(self, was_oinos, now_oinos):
        with tempfile.TemporaryDirectory() as prefix:
            (Path(prefix) / "system.reg").touch()
            app = mock.Mock()
            app.conf.wine_prefix = prefix
            with mock.patch.object(installer, "apply_wine_config"), \
                    mock.patch.object(installer, "_running_oinos", return_value=now_oinos), \
                    mock.patch.object(installer.wine, "set_default_renderer") as renderer, \
                    mock.patch.object(installer.utils, "installed_wine_build_name", return_value="x"):
                installer._finish_wine_switch(app, was_oinos)
        return renderer.called

    def test_moving_onto_oinos_chooses_dxvk_or_gl(self):
        self.assertTrue(self.run_finish(was_oinos=False, now_oinos=True))

    def test_oinos_to_oinos_keeps_the_users_renderer(self):
        self.assertFalse(self.run_finish(was_oinos=True, now_oinos=True))

    def test_other_wine_keeps_the_renderer(self):
        self.assertFalse(self.run_finish(was_oinos=False, now_oinos=False))
