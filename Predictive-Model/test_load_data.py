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
        self.assertEqual(frame.shape[0], 24)  # 3 games x 8 rows
        self.assertEqual(sorted(frame["Game ID"].unique()), ["E2025-48", "E2026-48", "U2026-48"])
        self.assertEqual(list(frame.columns), ld.COLUMNS)
        self.assertEqual(frame.columns[-1], "Game Result")
        self.assertEqual(set(frame.groupby("Game ID").size()), {8})
        one = frame[frame["Game ID"] == "E2026-48"]
        self.assertEqual(dict(zip(one["Team"].unique(), one.groupby("Team", sort=False)["Game Result"].first())),
                         {"MAD": 0, "OLY": 1})  # Madrid at home but OLY won 8-5
        self.assertAlmostEqual(float(one[(one["Team"] == "OLY") & (one["Period"] == 1)]["FG%"].iloc[0]), 100.0)

    def test_filters(self) -> None:
        self.assertEqual(ld.load_game_table(self.db, seasons=[2026]).shape[0], 16)
        self.assertEqual(ld.load_game_table(self.db, seasons=[2026], competitions=["E"]).shape[0], 8)
        self.assertEqual(ld.load_game_table(self.db, seasons=["E2025"]).shape[0], 8)
        self.assertEqual(ld.load_game_table(self.db, competitions=["U"]).shape[0], 8)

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
        connection.execute("UPDATE game_period_table SET table_version = NULL WHERE season_code = 'E2025'")
        connection.commit()
        connection.close()
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            frame = ld.load_game_table(self.db)
        self.assertEqual(sorted(frame["Game ID"].unique()), ["E2026-48", "U2026-48"])
        self.assertIn("E2025-48", next(iter(frame.attrs["skipped"].values())))
        lg.rebuild_tables(self.db)
        self.assertEqual(ld.load_game_table(self.db).shape[0], 24)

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
        for name in ("Game ID", "Period", "FG%", "ORtg", "Game Result"):
            self.assertIn(name, text)
        self.assertIn("Int64", text)
        self.assertTrue("object" in text or " str " in text)  # text columns: Game ID, Team... (name depends on pandas)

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
            self.assertIn("Rebuilt the game table of 1 games (8 rows)", out.getvalue())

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
    def test_rebuild_adds_the_cumulative_columns_to_a_stored_database(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            connection = sqlite3.connect(db)  # as the previous version left it
            for key, _, _ in lg.TEAM_STAT_LAYOUT:
                connection.execute(f"ALTER TABLE game_period_table DROP COLUMN {key}_cum")
            connection.execute("UPDATE game_period_table SET table_version = 2")
            connection.commit()
            connection.close()
            with self.assertRaises(RuntimeError):
                ld.load_game_table(db)
            lg.rebuild_tables(db)
            frame = ld.load_game_table(db)
            self.assertEqual(frame.shape, (8, len(ld.COLUMNS)))
            last = frame[(frame["Team"] == "OLY") & (frame["Period"] == 4)].iloc[0]
            self.assertEqual((last["PTS"], last["PTS_cum"]), (4, 8))

    def test_an_old_database_gets_the_version_column_and_rebuild_rewrites_it(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            connection = sqlite3.connect(db)
            connection.execute("ALTER TABLE game_period_table DROP COLUMN table_version")  # as an old database
            connection.execute("UPDATE game_period_table SET fg_pct = 1.0")  # old scale 0-1
            connection.commit()
            connection.close()
            connection = lg.connect(db)  # opening it migrates it
            try:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(game_period_table)")}
                self.assertIn("table_version", columns)
            finally:
                connection.close()
            report = lg.rebuild_tables(db)
            self.assertEqual((report["games"], report["rows"]), (1, 8))
            connection = lg.connect(db)
            try:
                versions = {row[0] for row in connection.execute("SELECT table_version FROM game_period_table")}
                top = connection.execute("SELECT MAX(fg_pct) FROM game_period_table").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(versions, {lg.TABLE_VERSION})
            self.assertEqual(top, 100.0)


if __name__ == "__main__":
    unittest.main()
