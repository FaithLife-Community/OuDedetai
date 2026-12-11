import abc
from pathlib import Path
from typing import Optional, Any

from ou_dedetai.database import SQLiteDatabase


class FaithlifeDatabase(SQLiteDatabase):
    def __init__(self, logos_app_dir: Path, logos_user_id: str):
        self.logos_app_dir = logos_app_dir
        self.logos_user_id = logos_user_id
        super().__init__(self._database_path())

    @abc.abstractmethod
    def _database_path(self) -> Path:
        pass


class LocalUserPreferencesManager(FaithlifeDatabase):
    def _database_path(self):
        return self.logos_app_dir / "Documents" / self.logos_user_id / "LocalUserPreferences" / "PreferencesManager.db"

    @property
    def app_local_preferences(self) -> Optional[str]:
        return self.fetch_one(
            "SELECT Data FROM Preferences WHERE `Type`='AppLocalPreferences' LIMIT 1"
        )

    @app_local_preferences.setter
    def app_local_preferences(self, value: str):
        self.query(
            "UPDATE Preferences SET Data= ? WHERE `Type`='AppLocalPreferences'",
            [value]
        )

    @staticmethod
    def set_opt_in_sql(val: bool) -> str:
        """SQL that sets OptIn in Logos's UpdateManagerPreferences row and leaves the
        row's other attributes as they are. Adds OptIn if the row has none.
        """
        want = '"true"' if val else '"false"'
        return (
            "UPDATE Preferences SET Data = CASE"
            " WHEN Data LIKE '%OptIn=\"%'"
            f" THEN replace(replace(Data, 'OptIn=\"true\"', 'OptIn={want}'), 'OptIn=\"false\"', 'OptIn={want}')"
            f" ELSE replace(Data, '<data', '<data OptIn={want}')"
            " END WHERE Type='UpdateManagerPreferences'"
        )

    def __enter__(self):
        super().__enter__()
        return self
