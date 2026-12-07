import sqlite3
import unittest
from unittest import mock

from ou_dedetai import logos


class TestMonitorForPotentialIssues(unittest.TestCase):
    def test_returns_once_logos_has_stopped(self):
        app = mock.Mock()
        app.conf._logos_appdata_dir = "/fake/appdata"
        manager = logos.LogosManager(app)
        manager.logos_state = logos.State.RUNNING
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                manager.logos_state = logos.State.STOPPED  # Logos closes
            if len(sleeps) > 10:
                raise AssertionError("still looping after Logos stopped")

        with mock.patch.object(logos.time, "sleep", side_effect=fake_sleep), \
                mock.patch.object(logos, "get_logos_user_id", return_value="user"):
            manager.monitor_for_potential_issues()  # must return, not loop forever
        self.assertEqual(len(sleeps), 2)



class TestSetOptInSql(unittest.TestCase):
    """set_opt_in_sql changes OptIn and leaves the rest of the row alone."""

    OTHER_ROW = '<data Theme="Dark" />'

    def run_sql(self, data: str, val: bool) -> str:
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE Preferences (Type TEXT, Data TEXT)")
        db.execute("INSERT INTO Preferences VALUES ('UpdateManagerPreferences', ?)", (data,))
        db.execute("INSERT INTO Preferences VALUES ('OtherPreferences', ?)", (self.OTHER_ROW,))
        db.execute(logos.set_opt_in_sql(val))
        row = db.execute("SELECT Data FROM Preferences WHERE Type='UpdateManagerPreferences'").fetchone()[0]
        other = db.execute("SELECT Data FROM Preferences WHERE Type='OtherPreferences'").fetchone()[0]
        self.assertEqual(other, self.OTHER_ROW)
        return row

    def test_turns_opt_in_off_and_keeps_the_other_attributes(self):
        row = self.run_sql(
            '<data OptIn="true" StartDownloadHour="2" StopDownloadHour="5" '
            'LatestUnsupportedMajorVersionUpdateFound="0" MarkNewResourcesAsCloud="false" />',
            False,
        )
        self.assertEqual(
            row,
            '<data OptIn="false" StartDownloadHour="2" StopDownloadHour="5" '
            'LatestUnsupportedMajorVersionUpdateFound="0" MarkNewResourcesAsCloud="false" />',
        )

    def test_turns_opt_in_on(self):
        row = self.run_sql('<data OptIn="false" MarkNewResourcesAsCloud="true" />', True)
        self.assertEqual(row, '<data OptIn="true" MarkNewResourcesAsCloud="true" />')

    def test_leaves_a_row_that_already_matches_unchanged(self):
        row = self.run_sql('<data OptIn="false" MarkNewResourcesAsCloud="false" />', False)
        self.assertEqual(row, '<data OptIn="false" MarkNewResourcesAsCloud="false" />')

    def test_adds_opt_in_when_the_row_has_none(self):
        row = self.run_sql('<data MarkNewResourcesAsCloud="false" />', False)
        self.assertEqual(row, '<data OptIn="false" MarkNewResourcesAsCloud="false" />')


class TestSetAutoUpdates(unittest.TestCase):
    def test_watches_the_preferences_db_with_the_opt_in_sql(self):
        app = mock.Mock()
        app.conf._logos_appdata_dir = "/fake/appdata"
        app.conf._logos_user_id = "user"
        logos.LogosManager(app).set_auto_updates(False)
        app.start_thread.assert_called_once_with(
            logos.database.watch_db,
            "/fake/appdata/Documents/user/LocalUserPreferences/PreferencesManager.db",
            [logos.set_opt_in_sql(False)],
        )

if __name__ == "__main__":
    unittest.main()
