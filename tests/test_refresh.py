"""Offline checks for the refresh pipeline: nothing here touches the network."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

import refresh
import scraper
from database import (
    connect,
    init_db,
    list_league_status,
    merge_game_logs,
    stored_game_codes,
    upsert_team_stats,
)
from scraper import annotate

LEAGUE_EL = {"league_code": "euroleague", "league_name": "Euroleague", "scope": "europe",
             "country": "Ευρώπη", "season": "2026-27", "url": "https://example.test/el"}
LEAGUE_TR = {"league_code": "turkish_bsl", "league_name": "Turkish BSL", "scope": "domestic",
             "country": "Τουρκία", "season": "2026-27", "url": "https://example.test/tr"}


def stat_row(name: str, ppg: float) -> dict:
    return {"team_name": name, "gp": 4, "mpg": 40, "ppg": ppg, "fgm": 28, "fga": 60, "fg_pct": 28 / 60,
            "tpm": 9, "tpa": 25, "tp_pct": 0.36, "ftm": 16, "fta": 20, "ft_pct": 0.8, "orb": 10,
            "drb": 24, "rpg": 34, "apg": 18, "spg": 7, "bpg": 3, "tov": 11, "pf": 19}


def game(team: str, code: int, rnd: int, points: float, allowed: float) -> dict:
    return {"team_name": team, "game_code": code, "round_number": rnd, "points": points,
            "points_allowed": allowed, "fgm": 25, "fga": 55, "tpm": 8, "tpa": 22, "ftm": 15, "fta": 20,
            "orb": 9, "drb": 25, "reb": 34, "ast": 17, "stl": 6, "blk": 3, "tov": 12, "pf": 18, "minutes": 40}


class GameLogTests(unittest.TestCase):
    def test_new_games_are_added_and_renumbered_in_round_order(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "basketball.db"
            first = pd.DataFrame([game("Olympiacos", 11, 1, 80, 70), game("Olympiacos", 25, 3, 90, 85)])
            merge_game_logs(first, "euroleague", "2026-27", db)
            self.assertEqual(stored_game_codes("euroleague", "2026-27", db), {11, 25})
            # a postponed round-2 game is played later; the same game 25 arrives again
            later = pd.DataFrame([game("Olympiacos", 18, 2, 77, 79), game("Olympiacos", 25, 3, 90, 85)])
            self.assertEqual(merge_game_logs(later, "euroleague", "2026-27", db), 3)
            with connect(db) as connection:
                rows = connection.execute(
                    "SELECT game_index, round_number, game_code FROM game_logs ORDER BY game_index"
                ).fetchall()
            self.assertEqual([tuple(row) for row in rows], [(1, 1, 11), (2, 2, 18), (3, 3, 25)])

    def test_only_unstored_games_are_requested(self) -> None:
        feed = {"data": [{"gameCode": code, "round": code, "played": True, "utcDate": "",
                          "local": {"club": {"name": "Olympiacos"}}, "road": {"club": {"name": "Real Madrid"}}}
                         for code in (1, 2, 3)]}
        requested: list[str] = []

        def fake_fetch(url: str) -> dict:
            if "/stats" in url:
                requested.append(url)
                side = {"total": {"points": 80, "fieldGoalsMadeTotal": 28, "fieldGoalsAttemptedTotal": 60}}
                return {"local": side, "road": side}
            return feed

        with mock.patch.object(scraper, "_fetch_json", fake_fetch):
            frame = scraper.collect_euro_game_logs("E", "E2026", "euroleague", "2026-27", skip_codes={1, 2})
        self.assertEqual(len(requested), 1)
        self.assertTrue(requested[0].endswith("/games/3/stats"))
        self.assertEqual(set(frame["game_code"]), {3})
        self.assertEqual(list(frame["points_allowed"]), [80.0, 80.0])


class PipelineTests(unittest.TestCase):
    def test_failed_league_keeps_old_numbers_and_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "basketball.db"
            site = Path(folder) / "stats-data.json"
            old = annotate(pd.DataFrame([stat_row("Anadolu Efes", 77.0)]), LEAGUE_TR, "RealGM")
            self.assertEqual(upsert_team_stats(old, db), 1)

            fresh = annotate(pd.DataFrame([stat_row("Olympiacos", 81.0)]), LEAGUE_EL, "Euroleague API")
            reports = [
                {"league": "Euroleague", "league_code": "euroleague", "season": "2026-27", "ok": True, "rows": 1},
                {"league": "Turkish BSL", "league_code": "turkish_bsl", "season": "2026-27", "ok": False,
                 "rows": 0, "error": "429 Too Many Requests"},
            ]
            with mock.patch.object(refresh, "scrape_all", return_value=(fresh, reports)), \
                 mock.patch.object(refresh, "refresh_played_opponents", return_value=0), \
                 mock.patch.object(refresh, "refresh_euro_game_logs", return_value={"euroleague": 0}), \
                 mock.patch.object(refresh, "refresh_advanced_stats", return_value={"advanced_rows": 2}):
                result = refresh.run_refresh(db_path=db, site_file=site, schedule=False)

            self.assertEqual(refresh.exit_code(result), 10)
            self.assertEqual(result["saved"], 1)
            payload = json.loads(site.read_text(encoding="utf-8"))
            names = {team["name"] for team in payload["teams"]}
            self.assertEqual(names, {"Olympiacos", "Anadolu Efes"})  # old Turkish row survived
            self.assertEqual(payload["league_status"]["turkish_bsl"]["ok"], False)
            self.assertEqual(payload["league_status"]["euroleague"]["ok"], True)
            with connect(db) as connection:
                latest = connection.execute("SELECT leagues_failed FROM refresh_log ORDER BY id DESC").fetchone()
            self.assertEqual(latest["leagues_failed"], 1)
            status = list_league_status("2026-27", db)
            self.assertIn("429", status["turkish_bsl"]["note"])
            self.assertIsNotNone(status["turkish_bsl"]["last_ok_at"])  # the stored data's age is still known

    def test_a_failing_step_does_not_block_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "basketball.db"
            site = Path(folder) / "stats-data.json"
            fresh = annotate(pd.DataFrame([stat_row("Olympiacos", 81.0)]), LEAGUE_EL, "Euroleague API")
            reports = [{"league": "Euroleague", "league_code": "euroleague", "season": "2026-27", "ok": True, "rows": 1}]
            with mock.patch.object(refresh, "scrape_all", return_value=(fresh, reports)), \
                 mock.patch.object(refresh, "refresh_played_opponents", side_effect=OSError("feed down")), \
                 mock.patch.object(refresh, "refresh_euro_game_logs", return_value={}), \
                 mock.patch.object(refresh, "refresh_advanced_stats", return_value={}):
                result = refresh.run_refresh(db_path=db, site_file=site, schedule=False)
            self.assertIn("opponents", result["errors"])
            self.assertTrue(site.exists())
            self.assertEqual(refresh.exit_code(result), 10)

    def test_a_failing_schedule_step_does_not_block_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "basketball.db"
            site = Path(folder) / "stats-data.json"
            fresh = annotate(pd.DataFrame([stat_row("Olympiacos", 81.0)]), LEAGUE_EL, "Euroleague API")
            reports = [{"league": "Euroleague", "league_code": "euroleague", "season": "2026-27", "ok": True, "rows": 1}]
            with mock.patch.object(refresh, "scrape_all", return_value=(fresh, reports)), \
                 mock.patch.object(refresh, "refresh_schedule", side_effect=RuntimeError("blocked")), \
                 mock.patch.object(refresh, "refresh_played_opponents", return_value=0), \
                 mock.patch.object(refresh, "refresh_euro_game_logs", return_value={}), \
                 mock.patch.object(refresh, "refresh_advanced_stats", return_value={}):
                result = refresh.run_refresh(db_path=db, site_file=site)
            self.assertIn("schedule", result["errors"])
            self.assertTrue(site.exists())

    def test_total_failure_exits_with_error(self) -> None:
        reports = [{"ok": False, "error": "x"}]
        result = {"errors": {}, "failed": reports, "reports": reports}
        self.assertEqual(refresh.exit_code(result), 2)


class RetryTests(unittest.TestCase):
    def test_failed_league_is_retried_after_the_pause(self) -> None:
        frame = annotate(pd.DataFrame([stat_row("Anadolu Efes", 77.0)]), LEAGUE_TR, "RealGM")
        calls = {"n": 0}

        def flaky(league: dict) -> tuple:
            calls["n"] += 1
            if calls["n"] == 1:
                return None, {"league": "Turkish BSL", "league_code": "turkish_bsl", "season": "2026-27",
                              "ok": False, "rows": 0, "error": "429"}
            return frame, {"league": "Turkish BSL", "league_code": "turkish_bsl", "season": "2026-27",
                           "ok": True, "rows": 1}

        with mock.patch.object(scraper, "_scrape_one", flaky), mock.patch.object(scraper.time, "sleep"):
            combined, reports = scraper.scrape_all(leagues=[LEAGUE_TR], retry_wait=0)
        self.assertEqual(calls["n"], 2)
        self.assertTrue(reports[0]["ok"])
        self.assertEqual(len(combined), 1)

    def test_rate_limit_waits_instead_of_giving_up(self) -> None:
        class Limited(Exception):
            pass

        responses = []
        waits: list[float] = []

        def fake_get(url, headers=None, timeout=None):
            response = mock.Mock()
            if len(responses) == 0:
                responses.append(1)
                error = scraper.requests.HTTPError("429")
                reply = mock.Mock(status_code=429, headers={"Retry-After": "7"})
                error.response = reply
                response.raise_for_status.side_effect = error
                return response
            response.raise_for_status.return_value = None
            response.text = "stats are not available for this season"
            return response

        with mock.patch.object(scraper._session, "get", fake_get), \
             mock.patch.object(scraper.time, "sleep", lambda seconds: waits.append(seconds)):
            text = scraper._fetch_rendered("https://basketball.realgm.com/x")
        self.assertIn("not available", text)
        self.assertIn(7.0, waits)


class EuroApiTests(unittest.TestCase):
    def test_429_is_waited_out(self) -> None:
        import io
        import urllib.error

        calls = {"n": 0}
        waits: list[float] = []

        class Reply(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(request, timeout=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {"Retry-After": "6"}, None)
            return Reply(b'{"ok": true}')

        with mock.patch.object(scraper.urllib.request, "urlopen", fake_open), \
             mock.patch.object(scraper.time, "sleep", lambda seconds: waits.append(seconds)):
            self.assertEqual(scraper._fetch_json("https://example.test/x"), {"ok": True})
        self.assertEqual(calls["n"], 3)
        self.assertIn(6.0, waits)

    def test_game_logs_are_saved_in_batches_until_all_are_stored(self) -> None:
        feed = {"data": [{"gameCode": code, "round": (code + 1) // 2, "played": True, "utcDate": "",
                          "local": {"club": {"name": "Olympiacos"}}, "road": {"club": {"name": "Real Madrid"}}}
                         for code in range(1, 31)]}

        def fake_fetch(url: str) -> dict:
            if "/stats" in url:
                side = {"total": {"points": 80, "fieldGoalsMadeTotal": 28, "fieldGoalsAttemptedTotal": 60}}
                return {"local": side, "road": side}
            return feed

        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "basketball.db"
            init_db(db)
            with mock.patch.object(scraper, "_fetch_json", fake_fetch), \
                 mock.patch.object(scraper, "euroleague_api_codes", return_value=("E", "E2026")), \
                 mock.patch.object(scraper, "GAME_LOG_BATCH", 12):
                report = scraper.refresh_euro_game_logs("2026-27", db)
                self.assertEqual(report["euroleague"], 30)
                self.assertEqual(len(stored_game_codes("euroleague", "2026-27", db)), 30)
                again = scraper.refresh_euro_game_logs("2026-27", db)  # nothing new: nothing requested
                self.assertEqual(again["euroleague"], 0)


if __name__ == "__main__":
    unittest.main()
