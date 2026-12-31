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


class TeamStatsTests(unittest.TestCase):
    """One period, numbers small enough to check by hand."""

    @staticmethod
    def events():
        a = [("2FGM",), ("2FGM",), ("3FGM",), ("3FGA",), ("FTM",), ("FTA",), ("O",), ("D",), ("D",), ("AS",),
             ("ST",), ("TO",), ("FV",), ("CM",), ("OF",)]
        b = [("2FGM",), ("2FGA",), ("2FGA",), ("3FGA",), ("FTM",), ("FTM",), ("D",), ("O",), ("O",), ("TO",),
             ("TO",), ("AS",)]
        rows = [ev(i, 1, "OLY", play[0]) for i, play in enumerate(a)]
        rows += [ev(100 + i, 2, "MAD", play[0]) for i, play in enumerate(b)]
        return lg.parse_pbp({"CodeTeamA": "OLY", "CodeTeamB": "MAD", "FirstQuarter": rows})[1]

    def test_basic_statistics(self) -> None:
        table = lg.team_period_stats(self.events(), "OLY", "MAD")
        a, b = table[1]["OLY"], table[1]["MAD"]
        self.assertEqual((a["points"], a["fgm"], a["fgm2"], a["fgm3"], a["ftm"]), (8, 3, 2, 1, 1))
        self.assertEqual((a["fga"], a["fga2"], a["fga3"], a["fta"]), (4, 2, 2, 2))
        self.assertEqual((a["reb"], a["orb"], a["drb"], a["ast"], a["stl"], a["blk"], a["tov"], a["pf"]),
                         (3, 1, 2, 1, 1, 1, 1, 2))  # pf = a personal foul + an offensive foul
        self.assertAlmostEqual(a["fg_pct"], 0.75)
        self.assertAlmostEqual(a["fg2_pct"], 1.0)
        self.assertAlmostEqual(a["fg3_pct"], 0.5)
        self.assertAlmostEqual(a["ft_pct"], 0.5)
        self.assertEqual((b["points"], b["fgm"], b["fga"], b["tov"], b["reb"]), (4, 1, 4, 2, 3))
        self.assertAlmostEqual(b["ft_pct"], 1.0)
        self.assertAlmostEqual(b["fg3_pct"], 0.0)

    def test_advanced_statistics(self) -> None:
        a = lg.team_period_stats(self.events(), "OLY", "MAD")[1]["OLY"]
        poss = 0.96 * (4 - 1 + 1 + 0.44 * 2)  # both teams have 4.6848
        self.assertAlmostEqual(a["possessions"], poss)
        self.assertAlmostEqual(a["off_rtg"], 800 / poss)
        self.assertAlmostEqual(a["def_rtg"], 400 / poss)
        self.assertAlmostEqual(a["ts_pct"], 8 / (2 * (4 + 0.44 * 2)))
        self.assertAlmostEqual(a["efg_pct"], 3.5 / 4)
        self.assertAlmostEqual(a["orb_pct"], 1 / (1 + 1))  # own ORB / (own ORB + opponent DRB)
        self.assertAlmostEqual(a["drb_pct"], 2 / (2 + 2))
        self.assertAlmostEqual(a["trb_pct"], 3 / 6)
        self.assertAlmostEqual(a["ast_pct"], 1 / 3)
        self.assertAlmostEqual(a["tov_pct"], 1 / (4 + 0.44 * 2 + 1))
        self.assertAlmostEqual(a["stl_pct"], 1 / poss)  # per opponent possession
        self.assertAlmostEqual(a["blk_pct"], 1 / 3)  # per opponent two-point attempt

    def test_whole_game_row_and_empty_denominators(self) -> None:
        rows = self.events() + lg.parse_pbp({"CodeTeamA": "OLY", "CodeTeamB": "MAD", "SecondQuarter": [
            ev(300, 12, "OLY", "2FGM"), ev(301, 12, "MAD", "D")]})[1]
        table = lg.team_period_stats(rows, "OLY", "MAD")
        self.assertEqual(sorted(table), [0, 1, 2])
        self.assertEqual(table[0]["OLY"]["points"], 10)
        self.assertEqual(table[2]["OLY"]["points"], 2)
        self.assertIsNone(table[2]["MAD"]["fg_pct"])  # no shots in that period
        self.assertEqual(table[2]["MAD"]["drb"], 1)
        text = lg.format_team_period_stats(table, {"OLY": "Olympiacos", "MAD": "Real Madrid"})
        self.assertIn("WHOLE GAME", text)
        self.assertIn("75.0%", text)

    def test_one_team_only_gives_nothing_to_compare(self) -> None:
        events = [e for e in self.events() if e["team_code"] == "OLY"]
        self.assertEqual(lg.team_period_stats(events, "OLY", ""), {})


class CommandTests(unittest.TestCase):
    def test_show_of_a_game_that_was_never_fetched_says_so_once(self) -> None:
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = lg.main(["show", "--season", "2026", "--game", "50", "--stats", "--db", str(Path(folder) / "x.db")])
            self.assertEqual(code, 1)
            self.assertEqual(out.getvalue().count("is not stored"), 1)
            self.assertIn("fetch", out.getvalue())

    def test_fetch_with_stats_prints_the_game_table(self) -> None:
        import contextlib
        import io
        from unittest import mock

        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with mock.patch.object(lg, "fetch_json", fake_fetch), contextlib.redirect_stdout(out):
                code = lg.main(["fetch", "--season", "2026", "--game", "48", "--stats", "--blocks", "--no-events",
                                "--db", str(Path(folder) / "x.db")])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Game table", text)
        self.assertIn("Game Result", text)
        self.assertIn("ORtg", text)
        self.assertIn("WHOLE GAME", text)  # --blocks


def full_game(live: bool = False, overtime: bool = False) -> dict:
    """A short complete game: Olympiacos (team A) 8 - 5 Real Madrid, a few events in each quarter."""
    payload = {
        "Live": live, "TeamA": "Olympiacos", "TeamB": "Real Madrid", "CodeTeamA": "OLY", "CodeTeamB": "MAD",
        "FirstQuarter": [ev(1, 2, "OLY", "2FGM", "V", "P1", 2, 0), ev(2, 5, "MAD", "3FGM", "C", "P3", 2, 3)],
        "SecondQuarter": [ev(3, 12, "OLY", "2FGM", "V", "P1", 4, 3), ev(4, 14, "OLY", "D", "F", "P4", 4, 3)],
        "ThirdQuarter": [ev(5, 22, "MAD", "2FGM", "L", "P5", 4, 5)],
        "FourthQuarter": [ev(6, 35, "OLY", "3FGM", "V", "P1", 7, 5), ev(7, 38, "OLY", "FTM", "V", "P1", 8, 5)],
    }
    if overtime:
        payload["ExtraTime"] = [ev(8, 42, "MAD", "3FGM", "C", "P3", 8, 8), ev(9, 44, "MAD", "2FGM", "C", "P3", 8, 10)]
    return payload


def feed_with_home(home_code: str, home_name: str, live: bool = False, overtime: bool = False):
    def fetch(url: str):
        if "PlayByPlay" in url:
            return full_game(live, overtime)
        return {"data": [{"gameCode": 48, "local": {"club": {"code": home_code, "name": home_name}}}]}
    return fetch


class GameTableTests(unittest.TestCase):
    def rows(self, fetcher, **options):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=fetcher, **options)
            connection = lg.connect(db)
            try:
                rows, source = lg.game_table_rows(connection, "E2026", 48, options.get("include_overtime", False))
                stored = connection.execute(
                    "SELECT team_code, period, game_result, points FROM game_period_table ORDER BY home DESC, period"
                ).fetchall()
            finally:
                connection.close()
            return rows, source, [tuple(r) for r in stored], db

    def test_eight_rows_home_first_and_game_result_on_every_row(self) -> None:
        rows, source, stored, _ = self.rows(feed_with_home("OLY", "Olympiacos"))
        self.assertEqual(source, "feed")
        self.assertEqual(len(rows), 8)
        self.assertEqual([(r["Team"], r["Period"]) for r in rows],
                         [("OLY", 1), ("OLY", 2), ("OLY", 3), ("OLY", 4), ("MAD", 1), ("MAD", 2), ("MAD", 3), ("MAD", 4)])
        # Game Result belongs to the team of each row: OLY won 8-5, so its rows are 1 and MAD's rows are 0
        self.assertEqual([r["Game Result"] for r in rows], [1, 1, 1, 1, 0, 0, 0, 0])
        self.assertEqual(list(rows[0])[-1], "Game Result")  # last column
        self.assertEqual(rows[3]["PTS"], 4)  # OLY quarter 4: 3FGM + FTM
        self.assertEqual(rows[0]["Home"], 1)
        # percentages are on the 0-100 scale: OLY quarter 1 is 1 of 1 from the field
        self.assertAlmostEqual(rows[0]["FG%"], 100.0)
        self.assertAlmostEqual(rows[0]["TS%"], 100.0)
        self.assertIsNone(rows[0]["3P%"])  # no three-point attempt: still empty, not 0
        self.assertAlmostEqual(rows[0]["ORtg"], 208.3333, places=3)  # ratings are not rescaled
        self.assertEqual(len(stored), 8)
        self.assertEqual(stored[0], ("OLY", 1, 1, 2.0))

    def test_game_result_does_not_depend_on_who_is_at_home(self) -> None:
        rows, source, _, _ = self.rows(feed_with_home("MAD", "Real Madrid"))
        self.assertEqual(source, "feed")
        self.assertEqual(rows[0]["Team"], "MAD")  # MAD at home: first rows
        self.assertEqual({(r["Team"], r["Game Result"]) for r in rows}, {("MAD", 0), ("OLY", 1)})  # OLY still won

    def test_home_is_matched_by_name_and_otherwise_assumed(self) -> None:
        rows, source, _, _ = self.rows(feed_with_home("XYZ", "Real Madrid Baloncesto"))
        self.assertEqual((source, rows[0]["Team"]), ("feed", "MAD"))
        rows, source, _, _ = self.rows(fake_fetch)  # the feed has no games list
        self.assertEqual((source, rows[0]["Team"]), ("assumed", "OLY"))

    def test_live_game_has_no_result_yet(self) -> None:
        rows, _, _, _ = self.rows(feed_with_home("OLY", "Olympiacos", live=True))
        self.assertEqual({r["Game Result"] for r in rows}, {None})

    def test_overtime_only_when_asked_but_it_decides_the_result(self) -> None:
        fetcher = feed_with_home("OLY", "Olympiacos", overtime=True)
        rows, _, _, _ = self.rows(fetcher)
        self.assertEqual(len(rows), 8)
        # 8-10 after the overtime: MAD won, whatever the periods 1-4 looked like
        self.assertEqual({(r["Team"], r["Game Result"]) for r in rows}, {("OLY", 0), ("MAD", 1)})
        rows, _, _, _ = self.rows(fetcher, include_overtime=True)
        self.assertEqual(len(rows), 10)
        self.assertEqual(sorted({r["Period"] for r in rows}), [1, 2, 3, 4, 5])

    def test_dataframe_and_text(self) -> None:
        try:
            import pandas  # noqa: F401
        except ImportError:
            self.skipTest("pandas is not installed")
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            frame = lg.game_dataframe(db, "E2026", 48)
            connection = lg.connect(db)
            try:
                text = lg.format_game_table(lg.game_table_rows(connection, "E2026", 48)[0])
            finally:
                connection.close()
        self.assertEqual(frame.shape[0], 8)
        self.assertEqual(frame.columns[-1], "Game Result")
        for label in ("PTS", "REB", "DREB", "OREB", "AST", "STL", "BLK", "TOV", "PF", "FGM", "2PM", "3PM", "FTM",
                      "FG%", "2P%", "3P%", "FT%", "FGA", "2PA", "3PA", "TS%", "eFG%", "ORB%", "DRB%", "TRB%", "AST%",
                      "TOV%", "STL%", "BLK%", "ORtg", "DRtg"):
            self.assertIn(label, frame.columns)
        self.assertIn("Game Result", text)


class CumulativeTests(unittest.TestCase):
    def rows(self, **options):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos", overtime=True), **options)
            connection = lg.connect(db)
            try:
                return lg.game_table_rows(connection, "E2026", 48, options.get("include_overtime", False))[0]
            finally:
                connection.close()

    def test_running_totals_match_the_score_of_the_feed(self) -> None:
        rows = {(r["Team"], r["Period"]): r for r in self.rows(include_overtime=True)}
        # score at the end of each period in full_game(overtime=True)
        for period, (oly, mad) in {1: (2, 3), 2: (4, 3), 3: (4, 5), 4: (8, 5), 5: (8, 10)}.items():
            self.assertEqual((rows["OLY", period]["PTS_cum"], rows["MAD", period]["PTS_cum"]), (oly, mad))

    def test_first_period_equals_itself_and_ratios_come_from_sums(self) -> None:
        rows = {(r["Team"], r["Period"]): r for r in self.rows()}
        first = rows["OLY", 1]
        for _, label, _ in lg.TEAM_STAT_LAYOUT:
            self.assertEqual(first[label], first[label + "_cum"], label)
        third = rows["MAD", 3]  # MAD: 1/1 three-pointers in Q1, 1/1 two-pointers in Q3
        self.assertEqual((third["FGM_cum"], third["FGA_cum"], third["PTS_cum"]), (2, 2, 5))
        self.assertAlmostEqual(third["eFG%_cum"], 125.0)
        self.assertEqual(list(third)[-1], "Game Result")

    def test_rebuild_reports_games_whose_totals_differ_from_the_feed_score(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "live_games.db"
            lg.collect_game("E2026", 48, db, fetcher=feed_with_home("OLY", "Olympiacos"))
            self.assertEqual(lg.rebuild_tables(db)["score_mismatch"], [])
            connection = lg.connect(db)
            with connection:
                connection.execute("UPDATE period_scores SET score_a = 99 WHERE period = 2")
            connection.close()
            self.assertEqual(lg.rebuild_tables(db)["score_mismatch"], ["E2026-48"])

    def test_later_periods_do_not_leak_backwards(self) -> None:
        full = lg.parse_pbp(full_game(overtime=True))[1]
        until_q2 = [e for e in full if e["period"] <= 2]
        self.assertEqual(lg.team_cumulative_stats(full, "OLY", "MAD")[2],
                         lg.team_cumulative_stats(until_q2, "OLY", "MAD")[2])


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
