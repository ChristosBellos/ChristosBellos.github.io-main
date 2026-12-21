"""Domestic game results from the RealGM daily schedule pages.

``/international/schedules/YYYY-MM-DD`` lists every international game of one
day, all leagues together, with the score of finished games. One request per
day therefore covers every domestic league. The days already read are stored,
so the first run walks the season from its start and later runs read only the
last few days.

From these games the app gets, for every league kept here (the domestic leagues
and the Basketball Champions League): the opponents each team has played, in
order, and the points its opponents scored (``opp_ppg``).
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

from bs4 import BeautifulSoup

from names import fold
from scraper import CURRENT_SEASON, LEAGUES, fetch_page

logger = logging.getLogger(__name__)

SCHEDULE_URL = "https://basketball.realgm.com/international/schedules/{day}"
EUROPEAN_CODES = frozenset({"euroleague", "eurocup"})  # these come from the official API
# RealGM names the competition differently from our own league list in places.
LEAGUE_NAME_ALIASES = {
    "adriatic league liga aba": "aba",
    "basketball champions league europe": "bcl",  # the "- Qualification" rounds are a different name and stay out
}

# A day page is ready when it holds game rows or says that nothing is scheduled.
READY_JS = (
    "() => document.querySelectorAll('table tr').length >= 2"
    " || /no games scheduled/i.test(document.body.innerText)"
)

_DATE_ROW = re.compile(r"^\s*\|\s*[A-Z][a-z]{2} \d{1,2}, \d{4}")
_TEAM = re.compile(
    r"\[([^\[\]]+)\]\(https://basketball\.realgm\.com/international/league/(\d+)/[^)\s]+/team/(\d+)/[^)\s]+\)"
)
_RESULT = re.compile(
    r"\[(\d+)\s*-\s*(\d+)[^\]]*\]\(https://basketball\.realgm\.com/international/boxscore/"
    r"(\d{4}-\d{2}-\d{2})/[^)\s]*?/(\d+)\)"
)
_PREVIEW = re.compile(
    r"https://basketball\.realgm\.com/international/preview/(\d{4}-\d{2}-\d{2})/[^)\s\"']*?/(\d+)"
)
_NO_GAMES = re.compile(r"no games scheduled", re.IGNORECASE)

ProgressFn = Callable[[int, int, str], None]


def league_by_name() -> dict[str, str]:
    """Folded RealGM competition name -> our league code, for the domestic leagues we keep."""
    mapping = {
        fold(league["league_name"]): league["league_code"]
        for league in LEAGUES
        if league["league_code"] not in EUROPEAN_CODES
    }
    mapping.update(LEAGUE_NAME_ALIASES)
    return mapping


def _game(
    away: str,
    home: str,
    league_name: str,
    away_score: str | None,
    home_score: str | None,
    day: str,
    game_id: str,
) -> dict[str, object]:
    return {
        "game_id": int(game_id),
        "game_date": day,
        "league_name": league_name,
        "away": away,
        "home": home,
        "away_score": float(away_score) if away_score is not None else None,
        "home_score": float(home_score) if home_score is not None else None,
    }


def _parse_markdown(text: str) -> list[dict[str, object]]:
    games: list[dict[str, object]] = []
    for line in text.splitlines():
        if not _DATE_ROW.match(line):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 5:
            continue
        away = _TEAM.search(cells[1])
        home = _TEAM.search(cells[2])
        if away is None or home is None:
            continue
        result = _RESULT.search(cells[3])
        preview = _PREVIEW.search(cells[3])
        league_name = re.split(r"<br\s*/?>", cells[4])[-1].strip()
        if result is not None:
            games.append(
                _game(away.group(1), home.group(1), league_name, result.group(1), result.group(2),
                      result.group(3), result.group(4))
            )
        elif preview is not None:
            games.append(
                _game(away.group(1), home.group(1), league_name, None, None, preview.group(1), preview.group(2))
            )
    return games


def _parse_html(text: str) -> list[dict[str, object]]:
    soup = BeautifulSoup(text, "lxml")
    games: list[dict[str, object]] = []
    for row in soup.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < 5:
            continue

        def team_name(cell) -> str | None:  # noqa: ANN001
            for anchor in cell.find_all("a", href=True):
                if "/team/" in anchor["href"] and anchor.get_text(strip=True):
                    return anchor.get_text(strip=True)
            return None

        away, home = team_name(cells[1]), team_name(cells[2])
        if not away or not home:
            continue
        link = next(
            (a for a in cells[3].find_all("a", href=True) if "/boxscore/" in a["href"] or "/preview/" in a["href"]),
            None,
        )
        if link is None:
            continue
        found = re.search(r"/(\d{4}-\d{2}-\d{2})/[^/]*/(\d+)/?$", link["href"])
        if found is None:
            continue
        lines = [line.strip() for line in cells[4].get_text("\n").split("\n") if line.strip()]
        league_name = lines[-1] if lines else ""
        score = re.match(r"(\d+)\s*-\s*(\d+)", link.get_text(strip=True))
        games.append(
            _game(away, home, league_name,
                  score.group(1) if score else None, score.group(2) if score else None,
                  found.group(1), found.group(2))
        )
    return games


def parse_schedule(text: str) -> list[dict[str, object]]:
    """Games of one schedule page, from the page HTML or from the reader's markdown."""
    if "<table" in text.lower():
        parsed = _parse_html(text)
        if parsed:
            return parsed
    return _parse_markdown(text)


def page_is_usable(text: str) -> bool:
    """True when the page holds game rows or states that no games are scheduled."""
    return bool(_NO_GAMES.search(text)) or bool(parse_schedule(text))


def domestic_games(text: str) -> list[dict[str, object]]:
    """Games of the leagues we keep (not the Euroleague or Eurocup), with their league code."""
    names = league_by_name()
    kept: list[dict[str, object]] = []
    for game in parse_schedule(text):
        code = names.get(fold(str(game["league_name"])))
        if code is not None:
            kept.append({**game, "league_code": code})
    return kept


def season_start(season: str = CURRENT_SEASON) -> date:
    override = os.environ.get("SCHEDULE_START", "").strip()
    if override:
        return date.fromisoformat(override)
    return date(int(season[:4]), 9, 20)


def refresh_schedule(
    season: str = CURRENT_SEASON,
    db_path: Path | str | None = None,
    progress: ProgressFn | None = None,
    *,
    today: date | None = None,
    start: date | None = None,
    refetch_days: int = 3,
    max_consecutive_failures: int = 3,
    force: bool = False,
) -> dict[str, int]:
    """Read every schedule day not stored yet, plus the last few days, and save the games.

    A day is saved as soon as it is read, so a closed window or a failure loses
    nothing; the next run continues with the remaining days. ``force`` reads
    every day again, which is needed once after a new league is added.
    """
    from database import schedule_days_done, store_schedule_day

    today = today or date.today()
    first = start or season_start(season)
    done = schedule_days_done(db_path)
    recent_from = today - timedelta(days=refetch_days)
    days: list[str] = []
    cursor = first
    while cursor <= today:
        stamp = cursor.isoformat()
        if force or stamp not in done or cursor >= recent_from:
            days.append(stamp)
        cursor += timedelta(days=1)

    saved_games = 0
    failed: list[str] = []
    in_a_row = 0
    stopped = False
    for index, day in enumerate(days):
        if progress:
            progress(index, len(days), f"Πρόγραμμα αγώνων {day}...")
        try:
            html = fetch_page(SCHEDULE_URL.format(day=day), accept=page_is_usable, ready_js=READY_JS)
        except Exception as exc:  # noqa: BLE001 - keep the other days
            logger.warning("Schedule %s failed: %s", day, exc)
            failed.append(day)
            in_a_row += 1
            if in_a_row >= max_consecutive_failures:
                # The source is blocking us: do not grind through the remaining days.
                logger.warning("Stopping the schedule after %s failed days in a row", in_a_row)
                stopped = True
                break
            continue
        in_a_row = 0
        games = domestic_games(html)
        for game in games:
            game["season"] = season
        store_schedule_day(day, games, db_path)
        saved_games += len(games)
    if progress:
        progress(len(days), len(days), "Ολοκληρώθηκε το πρόγραμμα αγώνων")
    return {
        "days": len(days),
        "games": saved_games,
        "failed_days": len(failed),
        "stopped_early": int(stopped),
        "remaining_days": len(days) - index - 1 if stopped else 0,
    }
