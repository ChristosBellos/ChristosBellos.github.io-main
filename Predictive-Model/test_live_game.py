"""Offline checks for live_game.py (play-by-play only): sample payloads, nothing touches the network."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import live_game as lg


def ev(num, minute, team, play, player="", pid="", a=None, b=None):
    return {"NUMBEROFPLAY": num, "CODETEAM": f" {team} " if team else "", "PLAYER_ID": f" {pid} " if pid else "",
            "PLAYTYPE": f" {play} ", "PLAYER": player, "MINUTE": minute, "MARKERTIME": "09:30",
            "POINTS_A": a, "POINTS_B": b, "COMMENT": "", "PLAYINFO": ""}


PBP = {
    "Live": True,
    "TeamA": "Olympiacos", "TeamB": "Real Madrid", "CodeTeamA": "OLY ", "CodeTeamB": "MAD ",
    "FirstQuarter": [
        ev(1, 1, "", "BP"),
        ev(2, 1, "OLY", "2FGM", "VEZENKOV", "P1", 2, 0),
        ev(3, 1, "OLY", "AS", "WALKUP", "P2", 2, 0),
        ev(4, 2, "MAD", "3FGA", "CAMPAZZO", "P3", 2, 0),
        ev(5, 2, "OLY", "D", "FALL", "P4", 2, 0),
        ev(6, 3, "MAD", "3FGM", "CAMPAZZO", "P3", 2, 3),
        ev(7, 10, "", "EP", a=2, b=3),
    ],
    "SecondQuarter": [
        ev(8, 11, "OLY", "FTM", "VEZENKOV", "P1", 3, 3),
        ev(9, 12, "MAD", "CM", "LLULL", "P5", 3, 3),
        ev(10, 13, "MAD", "XYZ", "LLULL", "P5", 3, 3),
    ],
    "ThirdQuarter": [], "FourthQuarter": [],
    "ExtraTime": [ev(11, 42, "OLY", "2FGM", "VEZENKOV", "P1", 5, 3)],
}


def fake_fetch(url: str):
    assert "Boxscore" not in url, "the box score must not be requested"
    return PBP


class ParseTests(unittest.TestCase):
    def test_season_codes(self) -> None:
        self.assertEqual(lg.season_code_for("E", "2026"), "E2026")
        self.assertEqual(lg.season_code_for("U", "2026-27"), "U2026")
        self.assertEqual(lg.season_code_for("E", "e2025"), "E2025")

    def test_events_are_cleaned_and_overtime_gets_its_number(self) -> None:
        meta, events = lg.parse_pbp(PBP)
        self.assertEqual((meta["team_a_code"], meta["team_b_code"], meta["live"]), ("OLY", "MAD", True))
        self.assertEqual(events[1]["team_code"], "OLY")
        self.assertEqual(events[1]["play_type"], "2FGM")
        self.assertEqual([e["period"] for e in events][-1], 5)
        self.assertEqual(len(events), 11)

    def test_period_statistics(self) -> None:
        _, events = lg.parse_pbp(PBP)
        stats, scores, unknown = lg.derive_period_stats(events)
        self.assertEqual(stats[(1, "OLY")]["points"], 2)
        self.assertEqual((stats[(1, "MAD")]["fga3"], stats[(1, "MAD")]["fgm3"]), (2, 1))
        self.assertEqual(stats[(2, "OLY")]["ftm"], 1)
        self.assertEqual(stats[(5, "OLY")]["points"], 2)
        self.assertEqual(scores[1], (2, 3))
        self.assertEqual(dict(unknown), {"XYZ": 1})

    def test_technical_foul_code_counts_as_a_foul(self) -> None:
        _, events = lg.parse_pbp(dict(PBP, ThirdQuarter=[ev(12, 25, "MAD", "CMT1", "LLULL", "P5", 5, 3)]))
        stats, _, unknown = lg.derive_period_stats(events)
        self.assertEqual(stats[(3, "MAD")]["pf"], 1)
        self.assertNotIn("CMT1", unknown)


class FeedShapeTests(unittest.TestCase):
    def test_forth_quarter_spelling_and_unknown_lists(self) -> None:
        payload = {k: v for k, v in PBP.items() if k != "FourthQuarter"}
        payload["ForthQuarter"] = [ev(20, 31, "MAD", "2FGM", "LLULL", "P5", 9, 9)]
        payload["SomethingNew"] = [ev(21, 35, "OLY", "2FGM", "X", "P9", 11, 9)]
        meta, events = lg.parse_pbp(payload)
        self.assertEqual(max(e["period"] for e in events if e["number_of_play"] == 20), 4)
        self.assertEqual(meta["period_keys"]["ForthQuarter"], 1)
        self.assertEqual(meta["ignored_keys"], {"SomethingNew": 1})
        self.assertEqual(len(events), 12)

    def test_score_check_compares_counted_points_with_the_feed_score(self) -> None:
        _, events = lg.parse_pbp(PBP)
        stats, scores, _ = lg.derive_period_stats(events)
        # counted: OLY 2 + 1 + 2 = 5, MAD 3; the feed shows 5-3 at its last scoring event
        self.assertIsNone(lg.score_check(stats, scores, "OLY", "MAD"))
        scores[5] = (7, 3)  # the feed says 7: a scoring event is missing in what we counted
        self.assertIn("missing", lg.score_check(stats, scores, "OLY", "MAD"))


class EventListTests(unittest.TestCase):
    def test_every_event_is_listed_and_only_new_ones_after_an_index(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=fake_fetch)
            connection = lg.connect(db)
            try:
                text, count, last = lg.format_events(connection, "E2026", 48)
                self.assertEqual(count, 11)
                self.assertEqual(len(text.splitlines()), 12)  # header + 11 events
                self.assertIn("VEZENKOV", text)
                self.assertIn("OT1", text)
                self.assertIn("2-0", text)
                again, none, _ = lg.format_events(connection, "E2026", 48, after_idx=last)
                self.assertEqual((again, none), ("", 0))
                _, tail, _ = lg.format_events(connection, "E2026", 48, after_idx=8)
                self.assertEqual(tail, 2)
            finally:
                connection.close()


class StoreTests(unittest.TestCase):
    def test_a_download_is_saved_and_repeated_without_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            report = lg.collect_game("E2026", 48, db, fetcher=fake_fetch)
            self.assertEqual((report["events"], report["live"]), (11, True))
            self.assertEqual(report["periods"], [1, 2, 5])
            lg.collect_game("E2026", 48, db, fetcher=fake_fetch)
            connection = lg.connect(db)
            try:
                count = lambda sql: connection.execute(sql).fetchone()[0]  # noqa: E731
                self.assertEqual(count("SELECT COUNT(*) FROM pbp_events"), 11)
                self.assertEqual(count("SELECT COUNT(*) FROM games"), 1)
                self.assertEqual(count("SELECT COUNT(*) FROM raw_payloads"), 1)  # identical downloads kept once
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                self.assertNotIn("box_players", tables)
                self.assertEqual(count("SELECT points FROM period_stats WHERE period = 1 AND team_code = 'OLY'"), 2)
                table = lg.format_period_table(connection, "E2026", 48)
            finally:
                connection.close()
            self.assertIn("Olympiacos", table)
            self.assertIn("OT1", table)

    def test_a_new_event_replaces_the_stored_game(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=fake_fetch)
            longer = dict(PBP, ThirdQuarter=[ev(12, 21, "MAD", "2FGM", "LLULL", "P5", 5, 5)])
            lg.collect_game("E2026", 48, db, fetcher=lambda url: longer)
            connection = lg.connect(db)
            try:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM pbp_events").fetchone()[0], 12)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_payloads").fetchone()[0], 2)
            finally:
                connection.close()

    def test_an_empty_feed_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(RuntimeError):
                lg.collect_game("E2026", 999, Path(folder) / "x.db", fetcher=lambda url: None)


if __name__ == "__main__":
    unittest.main()
