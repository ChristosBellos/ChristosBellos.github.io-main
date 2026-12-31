"""Offline checks for load_data.py: games of several seasons are stored and read back as one DataFrame."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
import warnings
from pathlib import Path

import live_game as lg
import load_data as ld
from test_live_game import feed_with_home, full_game


def incomplete_feed(url: str):
    payload = full_game()
    payload.pop("FourthQuarter")  # the feed has no fourth quarter
    if "PlayByPlay" in url:
        return payload
    return {"data": [{"gameCode": 48, "local": {"club": {"code": "OLY", "name": "Olympiacos"}}}]}


class LoadDataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.db = Path(self.folder.name) / "live_games.db"
        lg.collect_game("E2025", 48, self.db, fetcher=feed_with_home("OLY", "Olympiacos"))  # same code, other season
        lg.collect_game("E2026", 48, self.db, fetcher=feed_with_home("MAD", "Real Madrid"))
        lg.collect_game("U2026", 48, self.db, fetcher=feed_with_home("OLY", "Olympiacos"))

    def tearDown(self) -> None:
        self.folder.cleanup()

    def test_all_seasons_in_one_table_with_unique_game_ids(self) -> None:
        frame = ld.load_game_table(self.db)
        self.assertEqual(frame.shape[0], 12)  # 3 games x 4 periods
        self.assertEqual(sorted(frame["Game ID"].unique()), ["E2025-48", "E2026-48", "U2026-48"])
        self.assertEqual(list(frame.columns), ld.COLUMNS)
        self.assertEqual(frame.columns[-1], "Game Result")
        self.assertEqual(set(frame.groupby("Game ID").size()), {4})
        one = frame[frame["Game ID"] == "E2026-48"]
        self.assertEqual((set(one["Team_home"]), set(one["Team_away"])), ({"MAD"}, {"OLY"}))
        self.assertEqual(set(one["Game Result"]), {0})  # Madrid at home, OLY won 8-5
        self.assertAlmostEqual(float(one[one["Period"] == 1]["FG%_away"].iloc[0]), 100.0)
        self.assertEqual(set(frame[frame["Game ID"] == "E2025-48"]["Game Result"]), {1})

    def test_filters(self) -> None:
        self.assertEqual(ld.load_game_table(self.db, seasons=[2026]).shape[0], 8)
        self.assertEqual(ld.load_game_table(self.db, seasons=[2026], competitions=["E"]).shape[0], 4)
        self.assertEqual(ld.load_game_table(self.db, seasons=["E2025"]).shape[0], 4)
        self.assertEqual(ld.load_game_table(self.db, competitions=["U"]).shape[0], 4)

    def test_live_and_incomplete_games_are_left_out_with_a_reason(self) -> None:
        lg.collect_game("E2026", 49, self.db, fetcher=feed_with_home("OLY", "Olympiacos", live=True))
        lg.collect_game("E2026", 50, self.db, fetcher=incomplete_feed)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            frame = ld.load_game_table(self.db)
        self.assertEqual(frame["Game ID"].nunique(), 3)
        reasons = frame.attrs["skipped"]
        self.assertEqual(reasons["not finished (live or level)"], ["E2026-49"])
        self.assertEqual(reasons["fewer than 4 periods in the feed"], ["E2026-50"])
        self.assertEqual(len(caught), 2)
        everything = ld.load_game_table(self.db, finished_only=False, complete_only=False)
        self.assertEqual(everything["Game ID"].nunique(), 5)

    def test_games_stored_by_an_older_version_are_skipped_until_rebuilt(self) -> None:
        connection = sqlite3.connect(self.db)
        connection.execute("UPDATE game_period_wide SET table_version = NULL WHERE season_code = 'E2025'")
        connection.commit()
        connection.close()
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            frame = ld.load_game_table(self.db)
        self.assertEqual(sorted(frame["Game ID"].unique()), ["E2026-48", "U2026-48"])
        self.assertIn("E2025-48", next(iter(frame.attrs["skipped"].values())))
        lg.rebuild_tables(self.db)
        self.assertEqual(ld.load_game_table(self.db).shape[0], 12)

    def test_errors_are_explained(self) -> None:
        with self.assertRaises(FileNotFoundError):
            ld.load_game_table(Path(self.folder.name) / "missing.db")
        old = Path(self.folder.name) / "old.db"  # a database from before the version column existed
        connection = sqlite3.connect(old)
        connection.execute("CREATE TABLE game_period_table (season_code TEXT, game_code INTEGER)")
        connection.commit()
        connection.close()
        with self.assertRaises(RuntimeError) as raised:
            ld.load_game_table(old)
        self.assertIn("rebuild", str(raised.exception))

    def test_the_loader_does_not_change_the_database(self) -> None:
        before = self.db.read_bytes()
        ld.load_game_table(self.db)
        self.assertEqual(before, self.db.read_bytes())

    def test_database_summary_counts_without_loading(self) -> None:
        info = ld.database_summary(self.db)
        self.assertTrue(info["exists"])
        self.assertEqual(info["games"], 3)
        self.assertEqual(info["seasons"]["E2026"]["games"], 1)
        self.assertEqual(info["tables_by_version"], {lg.TABLE_VERSION: 3})
        self.assertEqual(info["games_with_overtime_rows"], 0)
        self.assertGreater(info["events"], 0)
        text = ld.format_summary(info)
        self.assertIn("Games stored: 3", text)
        self.assertIn("E2025: 1 games", text)
        missing = ld.database_summary(Path(self.folder.name) / "nope.db")
        self.assertFalse(missing["exists"])
        self.assertIn("No database file", ld.format_summary(missing))

    def test_column_overview_lists_every_column_with_its_type(self) -> None:
        frame = ld.load_game_table(self.db)
        text = ld.column_overview(frame)
        self.assertEqual(len(text.splitlines()), len(ld.COLUMNS) + 1)
        for name in ("Game ID", "Period", "FG%_home", "ORtg_cum_away", "Game Result"):
            self.assertIn(name, text)
        self.assertIn("Int64", text)
        self.assertTrue("object" in text or " str " in text)  # text columns: Game ID, Team... (name depends on pandas)

    def test_excel_export_reads_back_the_same_table(self) -> None:
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            self.skipTest("openpyxl is not installed")
        import pandas as pd

        target = Path(self.folder.name) / "out" / "games.xlsx"
        self.assertEqual(ld.export_to_excel(target, self.db), target)
        back = pd.read_excel(target)
        frame = ld.load_game_table(self.db)
        self.assertEqual(list(back.columns), list(frame.columns))
        pd.testing.assert_frame_equal(back, frame, check_dtype=False)
        ld.export_to_excel(target, self.db, seasons=[2026])
        self.assertEqual(len(pd.read_excel(target)), 8)
        with self.assertRaises(ValueError):
            ld.export_to_excel(Path(self.folder.name) / "games.csv", self.db)

    def test_summary_text(self) -> None:
        text = ld.describe(ld.load_game_table(self.db))
        self.assertIn("3 games", text)
        self.assertIn("E2025", text)


class CommandLineTests(unittest.TestCase):
    def test_rebuild_command_runs_without_season_or_competition(self) -> None:
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = lg.main(["rebuild", "--db", str(db)])
            self.assertEqual(code, 0)
            self.assertIn("Rebuilt the game table of 1 games (4 rows)", out.getvalue())

    def test_every_command_parses_its_own_arguments(self) -> None:
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "x.db")
            for argv in (["show", "--season", "2026", "--game", "1", "--db", db],
                         ["rebuild", "--db", db]):
                with contextlib.redirect_stdout(io.StringIO()):
                    lg.main(argv)  # must not raise


class EmptyDatabaseTests(unittest.TestCase):
    def test_an_empty_database_is_announced_not_silent(self) -> None:
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "data" / "live_games.db"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = lg.main(["rebuild", "--db", str(db)])
            self.assertEqual(code, 0)
            self.assertIn("Database:", out.getvalue())
            self.assertIn("No games are stored", out.getvalue())
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                frame = ld.load_game_table(db)
            self.assertTrue(frame.empty)
            self.assertTrue(any("No games are stored" in str(w.message) for w in caught))


class MigrationTests(unittest.TestCase):
    """A database of an earlier version: one row per team in game_period_table, no table with one row per period."""

    @staticmethod
    def make_old(db: Path) -> None:
        connection = sqlite3.connect(db)
        connection.execute("DROP TABLE game_period_wide")
        connection.execute("CREATE TABLE game_period_table (season_code TEXT, game_code INTEGER, team_code TEXT)")
        connection.commit()
        connection.close()

    def test_rebuild_rewrites_stored_games_and_removes_the_old_table(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            self.make_old(db)
            with self.assertRaises(RuntimeError):
                ld.load_game_table(db)
            report = lg.rebuild_tables(db)
            self.assertEqual((report["games"], report["rows"]), (1, 4))
            self.assertEqual(ld.load_game_table(db).shape, (4, len(ld.COLUMNS)))
            connection = sqlite3.connect(db)
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            connection.close()
            self.assertNotIn("game_period_table", tables)

    def test_old_games_are_reported_when_new_ones_are_fetched_before_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2025", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            self.make_old(db)
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            self.assertEqual(ld.database_summary(db)["tables_by_version"], {lg.TABLE_VERSION: 1, "old": 1})
            with warnings.catch_warnings(record=True):
                warnings.simplefilter("always")
                frame = ld.load_game_table(db)
            self.assertEqual(list(frame["Game ID"].unique()), ["E2026-48"])
            self.assertEqual(list(frame.attrs["skipped"].values()), [["E2025-48"]])


if __name__ == "__main__":
    unittest.main()
