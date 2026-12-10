import os
import sqlite3
import unittest

from tests.helpers import CONFIG, StoreCase
from tidy.store import Config, Store


class MigrateTest(StoreCase):
    """Index-Tabellen aus einer älteren Version (ohne Clip-Spalte `v`) müssen nach einem
    Update sofort wieder abfragbar sein — nicht erst nach dem nächsten NAS-Sync."""

    def test_old_file_table_gets_clip_column_and_queue_works(self):
        self.ingest([("users", "a/x.txt", 10, 1700000000), ("users", "a/y.jpg", 20, 1700000000)])
        info = self.store.info("alpha")
        db = os.path.join(self.tmp, "tidy.db")
        self.store.close()
        c = sqlite3.connect(db)
        # Spalte entfernen wie in einer Tabelle der Vorversion
        c.execute(f"ALTER TABLE {info.f} DROP COLUMN v")
        c.commit()
        c.close()
        self.store = Store(self.tmp, Config.from_dict(CONFIG))
        cols = {r[1] for r in sqlite3.connect(db).execute(f"PRAGMA table_info({info.f})")}
        self.assertIn("v", cols)
        self.assertTrue(self.queue()["cards"])  # keine "no such column"-Ausnahme mehr


if __name__ == "__main__":
    unittest.main()
