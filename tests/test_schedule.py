"""RealGM daily schedule: parsing, storage and what is derived from it. No network."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

import schedule
from database import (
    connect,
    domestic_opponent_rows,
    list_played_opponents,
    refresh_advanced_stats,
    schedule_days_done,
    store_schedule_day,
    upsert_team_stats,
)
from scraper import annotate, refresh_played_opponents

T = "https://basketball.realgm.com/international/league/{lid}/{slug}/team/{tid}/{name}/rosters"
LOGO = "![](https://basketball.realgm.com/images/x.png)"


def team(lid: int, slug: str, tid: int, name: str, logo: bool = False) -> str:
    url = T.format(lid=lid, slug=slug, tid=tid, name=name.replace(" ", "-"))
    link = f"[{name}]({url})"
    return f"[{LOGO}]({url})<br>{link}" if logo else link


PAOK = team(8, "Greek-HEBA-A1", 41, "PAOK BC", logo=True)
OLY = team(8, "Greek-HEBA-A1", 120, "Olympiacos", logo=True)
IRAKLIS = team(8, "Greek-HEBA-A1", 70, "Iraklis BC")
PAO = team(8, "Greek-HEBA-A1", 9, "Panathinaikos", logo=True)
DOXA = team(8, "Greek-HEBA-A1", 1822, "AE Doxa Lefkadas")
VIKOS = team(8, "Greek-HEBA-A1", 2698, "Vikos Ioanninon")
PROM = team(8, "Greek-HEBA-A1", 1765, "ASP Promitheas Patras")
ARIS = team(8, "Greek-HEBA-A1", 717, "Aris Midea Thessaloniki", logo=True)
REAL = team(4, "Spanish-ACB", 56, "Real Madrid")
BOX = "https://basketball.realgm.com/international/boxscore/2026-12-13/{slug}/{gid}"
PRE = "https://basketball.realgm.com/international/preview/2026-12-19/{slug}/{gid}"
VENUE = "[Peace and Friendship Stadium](https://basketball.realgm.com/info/venues/726/Peace)<br>Faliro, Piraeus (Greece)<br>Greek HEBA A1"

ROWS = "\n".join(
    [
        "| Date | Away Team | Home Team | Result | Venue |",
        "| --- | --- | --- | --- | --- |",
        f"| Dec 13, 2026<br>6:00 AM ET  | {PAOK} | {OLY} | [61-76]({BOX.format(slug='PAOK-BC-at-Olympiacos', gid=544063)}) | {VENUE} |",
        f"| Dec 13, 2026<br>9:00 AM ET  | {IRAKLIS} | {PAO} | [93-100]({BOX.format(slug='Iraklis-BC-at-Panathinaikos', gid=544064)}) | [Olympic Indoor Hall](https://basketball.realgm.com/info/venues/638/Olympic-Indoor-Hall)<br>Athens, Attica (Greece)<br>Greek HEBA A1 |",
        f"| Dec 13, 2026<br>10:00 AM ET | {DOXA} | {VIKOS} | [83-89]({BOX.format(slug='AE-Doxa-Lefkadas-at-Vikos-Ioanninon', gid=544065)}) | Greek HEBA A1 |",
        f"| Dec 19, 2026<br>8:00 AM ET  | {PROM} | {ARIS} | [Preview]({PRE.format(slug='ASP-Promitheas-Patras-at-Aris-Midea-Thessaloniki', gid=544066)}) | Greek HEBA A1 |",
        f"| Dec 19, 2026<br>1:30 AM ET  | Brisbane | Adelaide | [94-101]({BOX.format(slug='Brisbane-at-Adelaide', gid=524467)}) | Australian NBL |",
        # A Euroleague game: the team links carry each club's own league, only the Venue says Euroleague.
        f"| Dec 13, 2026<br>2:00 PM ET  | {OLY} | {REAL} | [80-85]({BOX.format(slug='Olympiacos-at-Real-Madrid', gid=999001)}) | Euroleague |",
    ]
)


class ParseTests(unittest.TestCase):
    def test_markdown_rows_give_teams_scores_ids_and_competition(self) -> None:
        games = {game["game_id"]: game for game in schedule.parse_schedule(ROWS)}
        first = games[544063]
        self.assertEqual((first["away"], first["home"]), ("PAOK BC", "Olympiacos"))
        self.assertEqual((first["away_score"], first["home_score"]), (61.0, 76.0))
        self.assertEqual(first["league_name"], "Greek HEBA A1")  # last line of the venue cell
        self.assertEqual(first["game_date"], "2026-12-13")
        self.assertEqual(games[544064]["league_name"], "Greek HEBA A1")
        self.assertEqual(games[544065]["league_name"], "Greek HEBA A1")
        upcoming = games[544066]
        self.assertIsNone(upcoming["home_score"])
        self.assertEqual(upcoming["game_date"], "2026-12-19")

    def test_html_table_is_read_the_same_way(self) -> None:
        html = f"""
        <table><tbody><tr><th>Date</th></tr>
        <tr><td>Dec 13, 2026<br>6:00 AM ET</td>
        <td><a href="{T.format(lid=8, slug='Greek-HEBA-A1', tid=41, name='PAOK-BC')}"><img src="x.png"></a><br>
            <a href="{T.format(lid=8, slug='Greek-HEBA-A1', tid=41, name='PAOK-BC')}">PAOK BC</a></td>
        <td><a href="{T.format(lid=8, slug='Greek-HEBA-A1', tid=120, name='Olympiacos')}">Olympiacos</a></td>
        <td><a href="{BOX.format(slug='PAOK-BC-at-Olympiacos', gid=544063)}">61-76</a></td>
        <td><a href="/info/venues/726/Peace">Peace and Friendship Stadium</a><br>Faliro, Piraeus (Greece)<br>Greek HEBA A1</td></tr>
        <tr><td>Dec 13, 2026</td><td><a href="{T.format(lid=8, slug='Greek-HEBA-A1', tid=70, name='Iraklis-BC')}">Iraklis BC</a></td>
        <td><a href="{T.format(lid=8, slug='Greek-HEBA-A1', tid=9, name='Panathinaikos')}">Panathinaikos</a></td>
        <td><a href="{PRE.format(slug='Iraklis-BC-at-Panathinaikos', gid=544064)}">Preview</a></td><td>Greek HEBA A1</td></tr>
        </tbody></table>"""
        games = {game["game_id"]: game for game in schedule.parse_schedule(html)}
        self.assertEqual((games[544063]["away"], games[544063]["home"]), ("PAOK BC", "Olympiacos"))
        self.assertEqual(games[544063]["home_score"], 76.0)
        self.assertEqual(games[544063]["league_name"], "Greek HEBA A1")
        self.assertIsNone(games[544064]["home_score"])

    def test_only_domestic_leagues_we_keep_are_taken(self) -> None:
        kept = schedule.domestic_games(ROWS)
        by_id = {game["game_id"]: game for game in kept}
        self.assertIn(544063, by_id)
        self.assertEqual(by_id[544063]["league_code"], "greek_a1")
        self.assertNotIn(524467, by_id)  # Australian NBL is not one of our leagues
        self.assertNotIn(999001, by_id)  # the Euroleague comes from the official API

    def test_page_check(self) -> None:
        self.assertTrue(schedule.page_is_usable("... No games scheduled. ..."))
        self.assertTrue(schedule.page_is_usable(ROWS))
        self.assertFalse(schedule.page_is_usable("<html>Just a moment...</html>"))


def stats_row(name: str, gp: int, ppg: float) -> dict:
    return {"team_name": name, "gp": gp, "mpg": 40, "ppg": ppg, "fgm": 28, "fga": 60, "fg_pct": 0.46,
            "tpm": 9, "tpa": 25, "tp_pct": 0.36, "ftm": 16, "fta": 20, "ft_pct": 0.8, "orb": 10,
            "drb": 24, "rpg": 34, "apg": 18, "spg": 7, "bpg": 3, "tov": 11, "pf": 19}


GREEK = {"league_code": "greek_a1", "league_name": "Greek HEBA A1", "scope": "domestic",
         "country": "Ελλάδα", "season": "2026-27", "url": "https://example.test/greek"}


def game(gid: int, day: str, home: str, away: str, hs: float | None, as_: float | None) -> dict:
    return {"game_id": gid, "game_date": day, "league_code": "greek_a1", "season": "2026-27",
            "home": home, "away": away, "home_score": hs, "away_score": as_}


class DerivedDataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.db = Path(self.folder.name) / "basketball.db"
        frame = annotate(
            pd.DataFrame([stats_row("Olympiacos", 2, 78.0), stats_row("PAOK BC", 1, 61.0)]),
            GREEK,
            "RealGM",
        )
        upsert_team_stats(frame, self.db)
        store_schedule_day("2026-12-13", [game(1, "2026-12-13", "Olympiacos", "PAOK BC", 76, 61)], self.db)
        store_schedule_day("2026-12-16", [game(2, "2026-12-16", "Iraklis BC", "Olympiacos", 70, 80),
                                          game(3, "2026-12-16", "Mykonos", "PAOK BC", None, None)], self.db)

    def tearDown(self) -> None:
        self.folder.cleanup()

    def test_opponents_follow_the_played_games_in_order(self) -> None:
        rows = domestic_opponent_rows("2026-27", self.db)
        oly = [row["opponent_name"] for row in rows if row["team_name"] == "Olympiacos"]
        self.assertEqual(oly, ["PAOK BC", "Iraklis BC"])
        self.assertNotIn("Mykonos", [row["opponent_name"] for row in rows])  # not played yet

    def test_refresh_replaces_domestic_opponents_and_keeps_the_rest(self) -> None:
        with connect(self.db) as connection:
            team_id = connection.execute("SELECT id FROM teams WHERE name = 'PAOK BC'").fetchone()["id"]
            connection.execute("INSERT INTO teams (name) VALUES ('Old Team')")
            old_id = connection.execute("SELECT id FROM teams WHERE name = 'Old Team'").fetchone()["id"]
            connection.execute(
                "INSERT INTO played_opponents (team_id, season, scope, opponent_name, game_order) VALUES (?, '2026-27', 'domestic', 'Somebody', 1)",
                (old_id,),
            )
            connection.commit()
        with mock.patch("scraper.collect_played_opponent_rows", return_value=[]):
            refresh_played_opponents("2026-27", self.db)
        opponents = list_played_opponents("2026-27", self.db)
        self.assertEqual(opponents["Olympiacos"]["domestic"], ["PAOK BC", "Iraklis BC"])
        self.assertEqual(opponents["Old Team"]["domestic"], ["Somebody"])  # no stored game: kept

    def test_points_allowed_come_from_the_results(self) -> None:
        report = refresh_advanced_stats(self.db)
        with connect(self.db) as connection:
            rows = {
                row["name"]: row
                for row in connection.execute(
                    "SELECT t.name, c.opp_ppg, c.def_rtg, c.net_rtg FROM competition_stats c JOIN teams t ON t.id = c.team_id"
                )
            }
        self.assertAlmostEqual(rows["Olympiacos"]["opp_ppg"], 65.5)  # (61 + 70) / 2
        self.assertIsNotNone(rows["Olympiacos"]["def_rtg"])
        self.assertIsNotNone(rows["Olympiacos"]["net_rtg"])
        self.assertAlmostEqual(rows["PAOK BC"]["opp_ppg"], 76.0)
        self.assertEqual(report["schedule_rows"], 2)

    def test_a_missing_day_never_gives_a_wrong_number(self) -> None:
        with connect(self.db) as connection:
            connection.execute("DELETE FROM schedule_games WHERE game_id = 2")
            connection.commit()
        refresh_advanced_stats(self.db)
        with connect(self.db) as connection:
            row = connection.execute(
                "SELECT c.opp_ppg FROM competition_stats c JOIN teams t ON t.id = c.team_id WHERE t.name = 'Olympiacos'"
            ).fetchone()
        self.assertIsNone(row["opp_ppg"])  # GP says 2 games, only 1 is known


class DownloadTests(unittest.TestCase):
    def test_days_are_read_once_and_only_recent_ones_again(self) -> None:
        pages: list[str] = []

        def fake_fetch(url: str, accept=None, ready_js=None) -> str:
            pages.append(url[-10:])
            return ROWS if url.endswith("2026-12-13") else "No games scheduled."

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(schedule, "fetch_page", fake_fetch):
            db = Path(folder) / "basketball.db"
            first = schedule.refresh_schedule("2026-27", db, today=date(2026, 12, 15), start=date(2026, 12, 12))
            self.assertEqual(first["days"], 4)  # 12th, 13th, 14th, 15th
            self.assertEqual(first["games"], 4)  # three Greek results and one Greek game not played yet
            self.assertEqual(schedule_days_done(db), {"2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"})
            pages.clear()
            schedule.refresh_schedule("2026-27", db, today=date(2026, 12, 20), start=date(2026, 12, 12))
            # 12th-15th are done and older than 3 days: not read again. 16th is new; 17th-20th are the recent days.
            self.assertEqual(sorted(pages), ["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"])

    def test_a_failed_day_is_retried_next_time(self) -> None:
        calls = {"n": 0}

        def flaky(url: str, accept=None, ready_js=None) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("blocked")
            return "No games scheduled."

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(schedule, "fetch_page", flaky):
            db = Path(folder) / "basketball.db"
            result = schedule.refresh_schedule("2026-27", db, today=date(2026, 12, 2), start=date(2026, 12, 1), refetch_days=0)
            self.assertEqual(result["failed_days"], 1)
            self.assertEqual(schedule_days_done(db), {"2026-12-02"})  # the 1st is not marked as read

    def test_it_stops_when_the_source_keeps_failing(self) -> None:
        calls = {"n": 0}

        def blocked(url: str, accept=None, ready_js=None) -> str:
            calls["n"] += 1
            raise RuntimeError("403")

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(schedule, "fetch_page", blocked):
            db = Path(folder) / "basketball.db"
            result = schedule.refresh_schedule("2026-27", db, today=date(2026, 12, 20), start=date(2026, 9, 20))
        self.assertEqual(calls["n"], 3)  # not ~90 attempts
        self.assertEqual(result["stopped_early"], 1)
        self.assertGreater(result["remaining_days"], 80)


BCL_ROWS = "\n".join(
    [
        "| Date | Away Team | Home Team | Result | Venue |",
        "| --- | --- | --- | --- | --- |",
        f"| Dec 15, 2026<br>12:00 PM ET | {team(8, 'Greek-HEBA-A1', 75, 'AEK Athens')} | {team(4, 'Spanish-ACB', 43, 'Unicaja')} | [80-90]({BOX.format(slug='AEK-Athens-at-Unicaja', gid=700001)}) | Basketball Champions League Europe |",
        f"| Dec 16, 2026<br>12:00 PM ET | {team(8, 'Greek-HEBA-A1', 98, 'Peristeri Betsson')} | {team(8, 'Greek-HEBA-A1', 75, 'AEK Athens')} | [70-82]({BOX.format(slug='Peristeri-Betsson-at-AEK-Athens', gid=700002)}) | Basketball Champions League Europe |",
        f"| Dec 17, 2026<br>12:00 PM ET | {team(8, 'Greek-HEBA-A1', 98, 'Peristeri Betsson')} | {team(4, 'Spanish-ACB', 43, 'Unicaja')} | [Preview]({PRE.format(slug='Peristeri-Betsson-at-Unicaja', gid=700003)}) | Basketball Champions League Europe |",
        f"| Dec 15, 2026<br>1:00 PM ET | {team(8, 'Greek-HEBA-A1', 98, 'Peristeri Betsson')} | {team(4, 'Spanish-ACB', 43, 'Unicaja')} | [60-70]({BOX.format(slug='Peristeri-Betsson-at-Unicaja', gid=700004)}) | Basketball Champions League Europe - Qualification |",
    ]
)


class ChampionsLeagueTests(unittest.TestCase):
    def test_bcl_games_are_kept_but_not_its_qualification(self) -> None:
        kept = {game["game_id"]: game for game in schedule.domestic_games(BCL_ROWS)}
        self.assertEqual(set(kept), {700001, 700002, 700003})
        self.assertEqual(kept[700001]["league_code"], "bcl")

    def test_bcl_opponents_are_europe_and_points_allowed_are_filled(self) -> None:
        bcl = {"league_code": "bcl", "league_name": "Basketball Champions League", "scope": "europe",
               "country": "Ευρώπη", "season": "2026-27", "url": "https://example.test/bcl"}
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "basketball.db"
            upsert_team_stats(
                annotate(pd.DataFrame([stats_row("AEK Athens", 2, 81.0), stats_row("Unicaja", 1, 90.0)]), bcl, "RealGM"),
                db,
            )
            store_schedule_day("2026-12-16", [{**g, "season": "2026-27"} for g in schedule.domestic_games(BCL_ROWS)], db)
            rows = domestic_opponent_rows("2026-27", db)
            aek = [(row["scope"], row["opponent_name"]) for row in rows if row["team_name"] == "AEK Athens"]
            self.assertEqual(aek, [("europe", "Unicaja"), ("europe", "Peristeri Betsson")])
            refresh_advanced_stats(db)
            with connect(db) as connection:
                opp = {
                    row["name"]: row["opp_ppg"]
                    for row in connection.execute(
                        "SELECT t.name, c.opp_ppg FROM competition_stats c JOIN teams t ON t.id = c.team_id"
                    )
                }
            self.assertAlmostEqual(opp["AEK Athens"], 80.0)  # (90 + 70) / 2
            self.assertAlmostEqual(opp["Unicaja"], 80.0)  # AEK scored 80


class EuropeMergeTests(unittest.TestCase):
    def test_feed_and_schedule_opponents_are_merged_and_renumbered(self) -> None:
        from scraper import _merge_europe_opponents

        api = [{"team_name": "X", "opponent_name": "A", "scope": "europe", "game_order": 1},
               {"team_name": "X", "opponent_name": "B", "scope": "europe", "game_order": 2}]
        sched = [{"team_name": "X", "opponent_name": "B", "scope": "europe", "game_order": 1},
                 {"team_name": "X", "opponent_name": "C", "scope": "europe", "game_order": 2}]
        merged = _merge_europe_opponents(api, sched)
        self.assertEqual([(r["opponent_name"], r["game_order"]) for r in merged], [("A", 1), ("B", 2), ("C", 3)])


if __name__ == "__main__":
    unittest.main()
