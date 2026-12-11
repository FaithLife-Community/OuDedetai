import sqlite3
import unittest

from ou_dedetai.database_faithlife import LocalUserPreferencesManager


class TestSetOptInSql(unittest.TestCase):
    """set_opt_in_sql changes OptIn and leaves the rest of the row alone."""

    OTHER_ROW = '<data Theme="Dark" />'

    def run_sql(self, data: str, val: bool) -> str:
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE Preferences (Type TEXT, Data TEXT)")
        db.execute("INSERT INTO Preferences VALUES ('UpdateManagerPreferences', ?)", (data,))
        db.execute("INSERT INTO Preferences VALUES ('OtherPreferences', ?)", (self.OTHER_ROW,))
        db.execute(LocalUserPreferencesManager.set_opt_in_sql(val))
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


if __name__ == "__main__":
    unittest.main()
