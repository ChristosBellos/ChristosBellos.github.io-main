"""Pull team averages from Euroleague and RealGM into a DataFrame.

RealGM sits behind Cloudflare and the Euroleague stats site is a JavaScript
app. ``requests`` hits each source directly. When the HTML has no stats
table, the same URL is read again through a text reader. If the Euroleague
page still has no table, the public team-statistics feed for season E2025
is used, and only when the RealGM Euroleague table is missing, so a club is
not counted twice.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import pandas as pd
import requests
from bs4 import BeautifulSoup

from names import canonical_team_name

logger = logging.getLogger(__name__)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,el;q=0.8",
}

READER_PREFIX = "https://r.jina.ai/"
# r.jina.ai allows about 20 requests a minute without a key. Pace the requests
# so the 17 RealGM leagues do not run into HTTP 429 half-way through a refresh.
# A free key from https://jina.ai in the JINA_API_KEY variable lifts the limit.
JINA_API_KEY = os.environ.get("JINA_API_KEY", "").strip()
JINA_MIN_INTERVAL = 0.4 if JINA_API_KEY else 3.4
REALGM_MIN_INTERVAL = 1.0
# Set REALGM_BROWSER=1 to read RealGM through a real Chrome window (needs
# `pip install playwright`). It is the most reliable answer to Cloudflare.
USE_BROWSER = os.environ.get("REALGM_BROWSER", "").strip().lower() in {"1", "true", "yes"}

EUROLEAGUE_PLAYERS_URL = (
    "https://www.euroleaguebasketball.net/en/euroleague/stats/players/"
    "?size=1000&viewType=traditional&statisticMode=perGame"
    "&seasonCode=E2025&seasonMode=Single&sortDirection=ascending&statistic="
)

EUROLEAGUE_TEAM_API = (
    "https://api-live.euroleague.net/v3/competitions/"
    "{competition}/statistics/teams/traditional"
)
EUROLEAGUE_GAMES_URL = (
    "https://api-live.euroleague.net/v2/competitions/{competition}/seasons/{season_code}/games"
)
EUROLEAGUE_GAME_STATS_URL = (
    "https://api-live.euroleague.net/v2/competitions/"
    "{competition}/seasons/{season_code}/games/{game_code}/stats"
)
ESAKE_TEAM_STATS_URL = "https://www.esake.gr/el/action/EsakeStats?mode=3"

CURRENT_SEASON = "2026-27"
PREVIOUS_SEASON = "2025-26"

LEAGUES: list[dict[str, str]] = [
    {
        "league_code": "euroleague",
        "league_name": "Euroleague",
        "scope": "europe",
        "country": "Ευρώπη",
        "season": CURRENT_SEASON,
        "url": (
            "https://basketball.realgm.com/international/league/1/Euroleague/"
            "team-stats/2027/points/Team_Totals"
        ),
    },
    {
        "league_code": "eurocup",
        "league_name": "Eurocup",
        "scope": "europe",
        "country": "Ευρώπη",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/2/Eurocup/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "bcl",
        "league_name": "Basketball Champions League",
        "scope": "europe",
        "country": "Ευρώπη",
        "season": CURRENT_SEASON,
        "url": (
            "https://basketball.realgm.com/international/league/106/"
            "Basketball-Champions-League-Europe/team-stats/2027/points/Team_Totals"
        ),
    },
    {
        "league_code": "aba",
        "league_name": "Liga ABA",
        "scope": "regional",
        "country": "Αδριατική",
        "season": CURRENT_SEASON,
        "url": (
            "https://basketball.realgm.com/international/league/18/"
            "Adriatic-League-Liga-ABA/team-stats/2027/points/Team_Totals"
        ),
    },
    {
        "league_code": "acb",
        "league_name": "Spanish ACB",
        "scope": "domestic",
        "country": "Ισπανία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/4/Spanish-ACB/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "greek_a1",
        "league_name": "Greek HEBA A1",
        "scope": "domestic",
        "country": "Ελλάδα",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/8/Greek-HEBA-A1/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "turkish_bsl",
        "league_name": "Turkish BSL",
        "scope": "domestic",
        "country": "Τουρκία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/7/Turkish-BSL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "israeli_bsl",
        "league_name": "Israeli BSL",
        "scope": "domestic",
        "country": "Ισραήλ",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/11/Israeli-BSL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "lega_a",
        "league_name": "Italian Lega Basket Serie A",
        "scope": "domestic",
        "country": "Ιταλία",
        "season": CURRENT_SEASON,
        "url": (
            "https://basketball.realgm.com/international/league/6/"
            "Italian-Lega-Basket-Serie-A/team-stats/2027/points/Team_Totals"
        ),
    },
    {
        "league_code": "jeep_elite",
        "league_name": "French Jeep Elite",
        "scope": "domestic",
        "country": "Γαλλία",
        "season": CURRENT_SEASON,
        "url": (
            "https://basketball.realgm.com/international/league/12/"
            "French-Jeep-Elite/team-stats/2027/points/Team_Totals"
        ),
    },
    {
        "league_code": "bbl",
        "league_name": "German BBL",
        "scope": "domestic",
        "country": "Γερμανία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/15/German-BBL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "lkl",
        "league_name": "Lithuanian LKL",
        "scope": "domestic",
        "country": "Λιθουανία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/10/Lithuanian-LKL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "serbian_kls",
        "league_name": "Serbian KLS",
        "scope": "domestic",
        "country": "Σερβία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/13/Serbian-KLS/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "slovenian_skl",
        "league_name": "Slovenian SKL",
        "scope": "domestic",
        "country": "Σλοβενία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/17/Slovenian-SKL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "bosnian_liga",
        "league_name": "Bosnian BiH Liga",
        "scope": "domestic",
        "country": "Βοσνία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/19/Bosnian-BiH-Liga/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "montenegrin_a",
        "league_name": "Montenegrin Prva A Liga",
        "scope": "domestic",
        "country": "Μαυροβούνιο",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/20/Montenegrin-Prva-A-Liga/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "polish_obl",
        "league_name": "Polish OBL",
        "scope": "domestic",
        "country": "Πολωνία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/21/Polish-OBL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "bulgarian_nbl",
        "league_name": "Bulgarian NBL",
        "scope": "domestic",
        "country": "Βουλγαρία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/26/Bulgarian-NBL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "latvian_lbl",
        "league_name": "Latvian LBL",
        "scope": "domestic",
        "country": "Λετονία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/27/Latvian-LBL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "romanian_divizia",
        "league_name": "Romanian Divizia A",
        "scope": "domestic",
        "country": "Ρουμανία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/31/Romanian-Divizia-A/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "british_bbl",
        "league_name": "British BBL",
        "scope": "domestic",
        "country": "Βρετανία",
        "season": CURRENT_SEASON,
        "url": "https://basketball.realgm.com/international/league/69/British-BBL/team-stats/2027/points/Team_Totals",
    },
    {
        "league_code": "estonian_latvian",
        "league_name": "Estonian-Latvian Basketball League",
        "scope": "domestic",
        "country": "Εσθονία-Λετονία",
        "season": CURRENT_SEASON,
        "url": (
            "https://basketball.realgm.com/international/league/123/"
            "Estonian-Latvian-Basketball-League/team-stats/2027/points/Team_Totals"
        ),
    },
]

LEAGUE_META = {
    league["league_code"]: {
        "league_name": league["league_name"],
        "scope": league["scope"],
        "country": league["country"],
    }
    for league in LEAGUES
}

HEADER_MAP = {
    "#": None,
    "team": "team_name",
    "gp": "gp",
    "mpg": "mpg",
    "ppg": "ppg",
    "fgm": "fgm",
    "fga": "fga",
    "fg%": "fg_pct",
    "3pm": "tpm",
    "3pa": "tpa",
    "3p%": "tp_pct",
    "ftm": "ftm",
    "fta": "fta",
    "ft%": "ft_pct",
    "orb": "orb",
    "drb": "drb",
    "rpg": "rpg",
    "apg": "apg",
    "spg": "spg",
    "bpg": "bpg",
    "tov": "tov",
    "pf": "pf",
}

STAT_FIELDS = [
    "gp",
    "mpg",
    "ppg",
    "fgm",
    "fga",
    "fg_pct",
    "tpm",
    "tpa",
    "tp_pct",
    "ftm",
    "fta",
    "ft_pct",
    "orb",
    "drb",
    "rpg",
    "apg",
    "spg",
    "bpg",
    "tov",
    "pf",
]

OUTPUT_COLUMNS = [
    "team_name",
    "league_code",
    "league_name",
    "scope",
    "country",
    "season",
    "source_name",
    "source_url",
    *STAT_FIELDS,
]

ProgressCallback = Callable[[int, int, str], None]

_session = requests.Session()
_session.headers.update(BROWSER_HEADERS)


def parse_number(value: object) -> float | None:
    """Parse a table cell into a float."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip().replace(",", ".")
    if text.lower() in {"", "-", "—", "na", "n/a", "none"}:
        return None
    text = text.replace("%", "")
    try:
        return float(text)
    except ValueError:
        return None


def parse_percent(value: object) -> float | None:
    """Parse a shooting percentage into a 0-1 ratio."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    raw = str(value).strip()
    marked = raw.endswith("%")
    number = parse_number(raw)
    if number is None:
        return None
    if marked or number > 1:
        return number / 100.0
    return number


def _is_challenge(text: str) -> bool:
    sample = text[:4000].lower()
    markers = (
        "just a moment",
        "performing security verification",
        "security checkpoint",
        "maybe requiring captcha",
        "enable javascript and cookies",
    )
    return any(marker in sample for marker in markers)


def _split_markdown_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [cell.strip() for cell in line.split("|")]


def _clean_team(cell: str) -> str:
    match = re.search(r"\[([^\]]+)\]", cell)
    text = match.group(1) if match else cell
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _is_stats_header(headers: list[str]) -> bool:
    folded = {header.strip().lower() for header in headers}
    return "team" in folded and "gp" in folded and ("ppg" in folded or "pts" in folded)


def _frame_from_rows(headers: list[str], records: list[list[str]]) -> pd.DataFrame:
    index: dict[str, int] = {}
    for position, header in enumerate(headers):
        field = HEADER_MAP.get(header.strip().lower())
        if field:
            index[field] = position
    if "team_name" not in index:
        return pd.DataFrame()

    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for record in records:
        if index["team_name"] >= len(record):
            continue
        team_name = canonical_team_name(_clean_team(record[index["team_name"]]))
        if not team_name or fold_token(team_name) in {"team", "totals", "average"}:
            continue
        item: dict[str, object] = {"team_name": team_name}
        for field, position in index.items():
            if field == "team_name":
                continue
            raw = record[position] if position < len(record) else None
            item[field] = parse_percent(raw) if field.endswith("_pct") else parse_number(raw)
        games = item.get("gp")
        if not isinstance(games, (int, float)) or games <= 0:
            continue
        if team_name in seen:
            continue
        seen.add(team_name)
        rows.append(item)
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows)


def fold_token(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()


def parse_markdown_table(text: str) -> pd.DataFrame:
    """Read the first markdown stats table in a rendered page."""
    lines = text.splitlines()
    header_at = None
    for index, line in enumerate(lines):
        if not line.strip().startswith("|"):
            continue
        headers = _split_markdown_row(line)
        if _is_stats_header(headers):
            header_at = index
            break
    if header_at is None:
        return pd.DataFrame()

    headers = _split_markdown_row(lines[header_at])
    records: list[list[str]] = []
    for line in lines[header_at + 1 :]:
        if not line.strip().startswith("|"):
            if records:
                break
            continue
        cells = _split_markdown_row(line)
        if cells and set(cells[0]) <= set("-: "):
            continue
        records.append(cells)
    return _frame_from_rows(headers, records)


def parse_html_table(html: str) -> pd.DataFrame:
    """Read the first HTML stats table."""
    if "<table" not in html.lower():
        return pd.DataFrame()
    soup = BeautifulSoup(html, "lxml")
    for table in soup.find_all("table"):
        header_row = table.find("tr")
        if header_row is None:
            continue
        headers = [cell.get_text(" ", strip=True) for cell in header_row.find_all(["th", "td"])]
        if not _is_stats_header(headers):
            continue
        records: list[list[str]] = []
        for row in table.find_all("tr")[1:]:
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]
            if cells:
                records.append(cells)
        frame = _frame_from_rows(headers, records)
        if not frame.empty:
            return frame
    return pd.DataFrame()


def season_unavailable(text: str) -> bool:
    """True when the stats page exists but the season has no games yet."""
    return "stats are not available for this season" in (text or "").lower()


def parse_stats_document(text: str) -> pd.DataFrame:
    """Parse either a markdown reader page or raw HTML into team averages."""
    if not text or _is_challenge(text):
        return pd.DataFrame()
    if "| Team |" in text or "| # | Team |" in text:
        frame = parse_markdown_table(text)
        if not frame.empty:
            return frame
    frame = parse_html_table(text)
    if not frame.empty:
        return frame
    return parse_markdown_table(text)


def annotate(frame: pd.DataFrame, league: dict[str, str], source_name: str) -> pd.DataFrame:
    """Attach league metadata to a parsed stats table."""
    if frame.empty:
        return pd.DataFrame(columns=OUTPUT_COLUMNS)
    annotated = frame.copy()
    annotated["league_code"] = league["league_code"]
    annotated["league_name"] = league["league_name"]
    annotated["scope"] = league["scope"]
    annotated["country"] = league["country"]
    annotated["season"] = league["season"]
    annotated["source_name"] = source_name
    annotated["source_url"] = league["url"]
    for field in STAT_FIELDS:
        if field not in annotated.columns:
            annotated[field] = None
    return annotated[OUTPUT_COLUMNS]


_last_request: dict[str, float] = {}
_pace_lock = threading.Lock()
GAME_LOG_BATCH = 12  # games downloaded and saved per batch
EURO_API_INTERVAL = 0.7  # seconds between requests to the Euroleague API (it answers 429 to bursts)


def _pace(key: str, interval: float) -> None:
    """Wait until at least ``interval`` seconds have passed since the last request for ``key``."""
    with _pace_lock:
        wait = _last_request.get(key, 0.0) + interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request[key] = time.monotonic()


def _fetch_direct(url: str, accept: Callable[[str], bool] | None = None) -> str | None:
    _pace("realgm", REALGM_MIN_INTERVAL)
    try:
        response = _session.get(url, timeout=20)
    except requests.RequestException as exc:
        logger.info("Direct request failed for %s: %s", url, exc)
        return None
    if response.status_code >= 400 or _is_challenge(response.text):
        logger.info("Direct request blocked for %s (%s)", url, response.status_code)
        return None
    if accept is not None:
        return response.text if accept(response.text) else None
    if season_unavailable(response.text):
        return response.text
    if parse_stats_document(response.text).empty and "application/json" not in response.headers.get(
        "content-type", ""
    ):
        return None
    return response.text


def _retry_after(response: requests.Response | None, default: float) -> float:
    try:
        return min(max(float(response.headers.get("Retry-After", default)), 1.0), 90.0)  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return default


def _fetch_rendered(url: str, accept: Callable[[str], bool] | None = None) -> str:
    last_error = "Ο πίνακας στατιστικών δεν ήταν διαθέσιμος."
    reader_url = READER_PREFIX + url
    headers = {"Accept": "text/plain", "User-Agent": BROWSER_HEADERS["User-Agent"]}
    if JINA_API_KEY:
        headers["Authorization"] = f"Bearer {JINA_API_KEY}"
    for attempt in range(4):
        _pace("jina", JINA_MIN_INTERVAL)
        try:
            response = _session.get(reader_url, headers=headers, timeout=90)
            response.raise_for_status()
        except requests.RequestException as exc:
            last_error = str(exc)
            reply = getattr(exc, "response", None)
            status = getattr(reply, "status_code", None)
            if status == 403:
                break
            if status == 429:
                pause = _retry_after(reply, 20.0 * (attempt + 1))
                logger.info("Reader rate limit for %s, waiting %.0fs", url, pause)
                time.sleep(pause)
            else:
                time.sleep(2.0 * (attempt + 1))
            continue
        if accept is not None:
            if accept(response.text):
                return response.text
            last_error = "Η σελίδα απάντησε χωρίς τα δεδομένα που χρειάζονται."
            time.sleep(2.0 * (attempt + 1))
            continue
        if season_unavailable(response.text):
            return response.text
        if _is_challenge(response.text) or parse_stats_document(response.text).empty:
            last_error = "Η σελίδα απάντησε χωρίς πίνακα στατιστικών."
            time.sleep(2.0 * (attempt + 1))
            continue
        return response.text
    raise RuntimeError(last_error)


class _Browser:
    """One shared Chrome window, so the Cloudflare check is passed once per refresh.

    The window is visible, so a "are you human" check can be clicked through; the
    answer is kept in the .browser-profile folder for the next runs. Set
    REALGM_BROWSER_HIDDEN=1 to push the window off screen once that works.
    """

    def __init__(self) -> None:
        self._playwright = None
        self._context = None

    def _debug_dump(self, page) -> None:  # noqa: ANN001
        """Keep what the browser saw, to find out why no stats table appeared."""
        try:
            folder = Path(__file__).resolve().parent / "debug"
            folder.mkdir(exist_ok=True)
            (folder / "realgm-last.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(folder / "realgm-last.png"), full_page=True)
            logger.info("Saved what the browser saw to %s", folder)
        except Exception as exc:  # noqa: BLE001
            logger.info("Could not save the debug page: %s", exc)

    def page_html(self, url: str, ready_js: str | None = None) -> str:
        if self._context is None:
            from playwright.sync_api import sync_playwright  # optional dependency

            self._playwright = sync_playwright().start()
            profile = str(Path(__file__).resolve().parent / ".browser-profile")
            args = []
            if os.environ.get("REALGM_BROWSER_HIDDEN", "").strip().lower() in {"1", "true", "yes"}:
                args.append("--window-position=-2000,0")
            try:
                self._context = self._playwright.chromium.launch_persistent_context(
                    profile, channel="chrome", headless=False, args=args
                )
            except Exception:  # noqa: BLE001 - Chrome missing, use bundled Chromium
                self._context = self._playwright.chromium.launch_persistent_context(
                    profile, headless=False, args=args
                )
        page = self._context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                # The page has empty layout tables; wait for one that holds real rows.
                page.wait_for_function(
                    ready_js or "() => document.querySelectorAll('table tbody tr, table tr').length >= 6",
                    timeout=90000,
                )
            except Exception:
                self._debug_dump(page)
                raise
            return page.content()
        finally:
            page.close()

    def close(self) -> None:
        if self._context is not None:
            self._context.close()
        if self._playwright is not None:
            self._playwright.stop()
        self._context = self._playwright = None


_browser = _Browser()


def _fetch_browser(
    url: str,
    accept: Callable[[str], bool] | None = None,
    ready_js: str | None = None,
) -> str | None:
    if not USE_BROWSER:
        return None
    try:
        html = _browser.page_html(url, ready_js)
    except Exception as exc:  # noqa: BLE001 - fall back to the reader
        logger.info("Browser read failed for %s: %s", url, exc)
        return None
    if accept is not None:
        return html if accept(html) else None
    if season_unavailable(html) or not parse_stats_document(html).empty:
        return html
    try:  # the page loaded but holds no stats table we can read: keep it for a look
        folder = Path(__file__).resolve().parent / "debug"
        folder.mkdir(exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9]+", "-", url.split("/league/")[-1])[:60]
        (folder / f"realgm-unreadable-{name}.html").write_text(html, encoding="utf-8")
        logger.info("Page loaded but no stats table could be read: saved debug/realgm-unreadable-%s.html", name)
    except OSError:
        pass
    return None


def fetch_page(
    url: str,
    accept: Callable[[str], bool] | None = None,
    ready_js: str | None = None,
) -> str:
    """Download a page: plain request, then Chrome if enabled, then the text reader.

    ``accept`` says whether a downloaded page holds what the caller needs; by
    default that is a RealGM statistics table. ``ready_js`` is what Chrome waits for.
    """
    direct = _fetch_direct(url, accept)
    if direct is not None and (
        accept(direct) if accept is not None else (season_unavailable(direct) or not parse_stats_document(direct).empty)
    ):
        return direct
    browsed = _fetch_browser(url, accept, ready_js)
    if browsed is not None:
        return browsed
    return _fetch_rendered(url, accept)


def _made_attempted(text: object) -> tuple[float | None, float | None]:
    raw = str(text or "").replace("–", "-").replace("—", "-")
    parts = re.split(r"\s*-\s*", raw)
    if len(parts) != 2:
        return None, None
    return parse_number(parts[0]), parse_number(parts[1])


def parse_esake_team_stats(html: str) -> pd.DataFrame:
    """Read the ESAKE team totals table (GP, points, shooting, rebounds)."""
    if not html or _is_challenge(html):
        return pd.DataFrame()
    soup = BeautifulSoup(html, "lxml")
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for table in soup.find_all("table"):
        header = None
        for row in table.find_all("tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
            folded = [fold_token(cell) for cell in cells]
            if header is None:
                if "gp" in folded and ("ομαδα" in folded or "ομάδα" in folded):
                    header = {fold_token(cell): index for index, cell in enumerate(cells)}
                continue
            if len(cells) < 8:
                continue
            raw_name = cells[header.get("ομαδα", header.get("ομάδα", 0))]
            raw_name = re.sub(r"^\d+\s+", "", raw_name).strip()
            team_name = canonical_team_name(raw_name)
            if not team_name or team_name in seen:
                continue
            two_made, two_att = _made_attempted(cells[header.get("2pm-a", -1)] if "2pm-a" in header else "")
            three_made, three_att = _made_attempted(cells[header.get("3pm-a", -1)] if "3pm-a" in header else "")
            ft_made, ft_att = _made_attempted(cells[header.get("ftm-a", -1)] if "ftm-a" in header else "")
            gp = parse_number(cells[header["gp"]]) if "gp" in header else None
            if not isinstance(gp, (int, float)) or gp <= 0:
                continue
            fgm = (two_made or 0) + (three_made or 0)
            fga = (two_att or 0) + (three_att or 0)
            points = parse_number(cells[header["p"]]) if "p" in header else None
            ppg = parse_number(cells[header["ppg"]]) if "ppg" in header else None
            if ppg is None and points is not None:
                ppg = points / gp
            def cell(key: str) -> float | None:
                if key not in header:
                    return None
                return parse_number(cells[header[key]])

            item = {
                "team_name": team_name,
                "gp": gp,
                "mpg": 40.0,
                "ppg": ppg if ppg is not None else (points / gp if points is not None else None),
                "fgm": fgm / gp,
                "fga": fga / gp,
                "fg_pct": fgm / fga if fga else None,
                "tpm": (three_made or 0) / gp,
                "tpa": (three_att or 0) / gp,
                "tp_pct": (three_made / three_att) if three_made is not None and three_att else None,
                "ftm": (ft_made or 0) / gp,
                "fta": (ft_att or 0) / gp,
                "ft_pct": (ft_made / ft_att) if ft_made is not None and ft_att else None,
                "orb": (cell("o.rebs") or 0) / gp,
                "drb": (cell("d.rebs") or 0) / gp,
                "rpg": (cell("rebs") or 0) / gp,
                "apg": (cell("ast") or 0) / gp,
                "spg": (cell("stl") or 0) / gp,
                "bpg": (cell("blk") or 0) / gp,
                "tov": (cell("to") or 0) / gp,
                "pf": (cell("fouls f") or cell("fouls") or 0) / gp,
            }
            seen.add(team_name)
            rows.append(item)
        if rows:
            break
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def scrape_esake_team_stats() -> pd.DataFrame:
    """Download current Stoiximan GBL team averages from ESAKE."""
    try:
        response = _session.get(ESAKE_TEAM_STATS_URL, timeout=40)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Η ΕΣΑΚΕ δεν απάντησε: {exc}") from exc
    frame = parse_esake_team_stats(response.content.decode("utf-8", "replace"))
    if frame.empty:
        raise RuntimeError("Δεν βρέθηκε πίνακας ομάδων στην ΕΣΑΚΕ.")
    return frame


def scrape_league(league: dict[str, str]) -> pd.DataFrame:
    """Scrape one competition table into a clean DataFrame.

    Euroleague and Eurocup always come from the live official feed so the
    GP matches the latest finished round. The Greek league comes from ESAKE.
    An empty frame means the season page loaded and has no games yet.
    """
    if euroleague_api_codes(league["league_code"], league["season"]):
        frame = euroleague_fallback(league)
        if frame.empty:
            raise RuntimeError(f"Ο επίσημος πίνακας για {league['league_name']} είναι κενός.")
        return frame
    if league["league_code"] == "greek_a1":
        return annotate(scrape_esake_team_stats(), league, "ΕΣΑΚΕ")
    document = fetch_page(league["url"])
    if season_unavailable(document):
        return pd.DataFrame(columns=OUTPUT_COLUMNS)
    frame = parse_stats_document(document)
    if frame.empty:
        raise RuntimeError(f"Δεν βρέθηκε πίνακας για {league['league_name']}.")
    return annotate(frame, league, "RealGM")


def _percent_or_ratio(made: float, attempted: float, fallback: object) -> float | None:
    if attempted:
        return made / attempted
    return parse_percent(fallback)


def fetch_euroleague_team_api(competition: str, season_code: str) -> list[dict[str, object]]:
    """Read traditional per-game team stats from the Euroleague stats feed."""
    response = _session.get(
        EUROLEAGUE_TEAM_API.format(competition=competition),
        params={
            "statisticMode": "PerGame",
            "SeasonMode": "Single",
            "SeasonCode": season_code,
            "limit": 200,
        },
        headers={"Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    rows: list[dict[str, object]] = []
    for item in payload.get("teams", []):
        team = item.get("team") or {}
        name = canonical_team_name(str(team.get("name") or ""))
        two_made = parse_number(item.get("twoPointersMade")) or 0.0
        two_attempted = parse_number(item.get("twoPointersAttempted")) or 0.0
        three_made = parse_number(item.get("threePointersMade")) or 0.0
        three_attempted = parse_number(item.get("threePointersAttempted")) or 0.0
        free_made = parse_number(item.get("freeThrowsMade")) or 0.0
        free_attempted = parse_number(item.get("freeThrowsAttempted")) or 0.0
        made = two_made + three_made
        attempted = two_attempted + three_attempted
        rows.append(
            {
                "team_name": name,
                "gp": parse_number(item.get("gamesPlayed")),
                "mpg": parse_number(item.get("minutesPlayed")),
                "ppg": parse_number(item.get("pointsScored")),
                "fgm": made,
                "fga": attempted,
                "fg_pct": _percent_or_ratio(made, attempted, None),
                "tpm": three_made,
                "tpa": three_attempted,
                "tp_pct": _percent_or_ratio(
                    three_made, three_attempted, item.get("threePointersPercentage")
                ),
                "ftm": free_made,
                "fta": free_attempted,
                "ft_pct": _percent_or_ratio(free_made, free_attempted, item.get("freeThrowsPercentage")),
                "orb": parse_number(item.get("offensiveRebounds")),
                "drb": parse_number(item.get("defensiveRebounds")),
                "rpg": parse_number(item.get("totalRebounds")),
                "apg": parse_number(item.get("assists")),
                "spg": parse_number(item.get("steals")),
                "bpg": parse_number(item.get("blocks")),
                "tov": parse_number(item.get("turnovers")),
                "pf": parse_number(item.get("foulsCommited")),
            }
        )
    return rows


def euroleague_api_codes(league_code: str, season: str) -> tuple[str, str] | None:
    """Map a league and season label to the Euroleague feed codes."""
    start_year = season.split("-")[0]
    if league_code == "euroleague":
        return "E", f"E{start_year}"
    if league_code == "eurocup":
        return "U", f"U{start_year}"
    return None


def _averages_from_logs(logs: pd.DataFrame, league: dict[str, str]) -> pd.DataFrame:
    """Turn per-game lines into one GP-weighted average row per team."""
    if logs is None or logs.empty:
        return pd.DataFrame(columns=OUTPUT_COLUMNS)
    rows: list[dict[str, object]] = []
    for name, games in logs.groupby("team_name", sort=False):
        played = len(games)

        def total(column: str) -> float:
            return float(games[column].fillna(0).sum())

        fgm, fga = total("fgm"), total("fga")
        tpm, tpa = total("tpm"), total("tpa")
        ftm, fta = total("ftm"), total("fta")
        opponent = None
        if "points_allowed" in games.columns and games["points_allowed"].notna().all():
            opponent = total("points_allowed") / played
        rows.append(
            {
                "team_name": name,
                "gp": float(played),
                "mpg": total("minutes") / played,
                "ppg": total("points") / played,
                "fgm": fgm / played,
                "fga": fga / played,
                "fg_pct": fgm / fga if fga else None,
                "tpm": tpm / played,
                "tpa": tpa / played,
                "tp_pct": tpm / tpa if tpa else None,
                "ftm": ftm / played,
                "fta": fta / played,
                "ft_pct": ftm / fta if fta else None,
                "orb": total("orb") / played,
                "drb": total("drb") / played,
                "rpg": total("reb") / played,
                "apg": total("ast") / played,
                "spg": total("stl") / played,
                "bpg": total("blk") / played,
                "tov": total("tov") / played,
                "pf": total("pf") / played,
                "opp_ppg": opponent,
            }
        )
    frame = pd.DataFrame(rows)
    annotated = annotate(frame, league, "Euroleague API")
    if not annotated.empty and "opp_ppg" in frame.columns:
        annotated = annotated.merge(frame[["team_name", "opp_ppg"]], on="team_name", how="left")
    return annotated


def _club_name(game: dict, side: str) -> str:
    club = ((game.get(side) or {}).get("club") or {})
    return canonical_team_name(str(club.get("name") or ""))


def opponent_rows_from_games(games: list[dict], scope: str = "europe") -> list[dict[str, object]]:
    """Unique opponents in the order each team first played them."""
    played = [game for game in games if game.get("played")]
    played.sort(
        key=lambda game: (game.get("round") or 0, game.get("utcDate") or "", game.get("gameCode") or 0)
    )
    seen: dict[str, list[str]] = {}
    rows: list[dict[str, object]] = []
    for game in played:
        local = _club_name(game, "local")
        road = _club_name(game, "road")
        if not local or not road or local == road:
            continue
        for team_name, opponent_name in ((local, road), (road, local)):
            names = seen.setdefault(team_name, [])
            if opponent_name in names:
                continue
            names.append(opponent_name)
            rows.append(
                {
                    "team_name": team_name,
                    "opponent_name": opponent_name,
                    "scope": scope,
                    "game_order": len(names),
                }
            )
    return rows


def collect_played_opponent_rows(season: str = CURRENT_SEASON) -> list[dict[str, object]]:
    """Read finished Euroleague and Eurocup games through the latest round."""
    rows: list[dict[str, object]] = []
    games: list[dict] = []
    for league_code in ("euroleague", "eurocup"):
        codes = euroleague_api_codes(league_code, season)
        if codes is None:
            continue
        competition, season_code = codes
        payload = _fetch_json(
            EUROLEAGUE_GAMES_URL.format(competition=competition, season_code=season_code) + "?limit=600"
        )
        games.extend(payload.get("data") or [])
    rows.extend(opponent_rows_from_games(games, "europe"))
    return rows


def _merge_europe_opponents(
    api_rows: list[dict[str, object]],
    schedule_rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Unique European opponents per team: official feed first, then the schedule, renumbered."""
    order: dict[str, list[str]] = {}
    for row in [*api_rows, *schedule_rows]:
        if row.get("scope") != "europe":
            continue
        names = order.setdefault(str(row["team_name"]), [])
        opponent = str(row["opponent_name"])
        if opponent not in names:
            names.append(opponent)
    merged = [row for row in api_rows if row.get("scope") != "europe"]
    for team_name, opponents in order.items():
        for index, opponent in enumerate(opponents, start=1):
            merged.append(
                {"team_name": team_name, "opponent_name": opponent, "scope": "europe", "game_order": index}
            )
    return merged


def refresh_played_opponents(season: str = CURRENT_SEASON, db_path: Path | str | None = None) -> int:
    """Replace European opponents from the live feed and domestic ones from the stored results.

    A team with no stored domestic game keeps its earlier domestic list.
    """
    from database import domestic_opponent_rows, list_played_opponents, replace_played_opponents

    existing = list_played_opponents(season, db_path)
    rows = collect_played_opponent_rows(season)
    scheduled = domestic_opponent_rows(season, db_path)
    # Games of the Champions League come from the RealGM schedule as scope "europe";
    # they join the Euroleague/Eurocup list of the same team (no repeated opponent).
    rows = _merge_europe_opponents(rows, [row for row in scheduled if row["scope"] == "europe"])
    scheduled = [row for row in scheduled if row["scope"] == "domestic"]
    covered = {str(row["team_name"]) for row in scheduled}
    rows.extend(scheduled)
    for team_name, buckets in existing.items():
        if team_name in covered:
            continue
        for index, opponent_name in enumerate(buckets.get("domestic") or [], start=1):
            rows.append(
                {
                    "team_name": team_name,
                    "opponent_name": opponent_name,
                    "scope": "domestic",
                    "game_order": index,
                }
            )
    return replace_played_opponents(rows, season, db_path)


def refresh_euro_game_logs(
    season: str = CURRENT_SEASON,
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Store every finished Euroleague and Eurocup game line, fetching only the new games."""
    from database import merge_game_logs, stored_game_codes

    report: dict[str, int] = {}
    for league_code in ("euroleague", "eurocup"):
        codes = euroleague_api_codes(league_code, season)
        if codes is None:
            continue
        competition, season_code = codes
        known = stored_game_codes(league_code, season, db_path)
        tried: set[int] = set()
        added = 0
        # Small batches, each saved at once: a rate limit or a closed window
        # loses at most one batch, and the next run continues where this one stopped.
        while True:
            fresh = collect_euro_game_logs(
                competition,
                season_code,
                league_code,
                season,
                skip_codes=known | tried,
                max_games=GAME_LOG_BATCH,
            )
            attempted = {code for code in fresh.attrs.get("attempted", []) if code is not None}
            if not attempted:
                break
            tried |= attempted
            if not fresh.empty:
                merge_game_logs(fresh, league_code, season, db_path)
                added += int(len(fresh)) // 2
        report[league_code] = added
    return report


def played_euro_games(league_code: str, season: str) -> int | None:
    """How many Euroleague or Eurocup games have a final score, if the feed answers."""
    codes = euroleague_api_codes(league_code, season)
    if codes is None:
        return None
    competition, season_code = codes
    payload = _fetch_json(
        EUROLEAGUE_GAMES_URL.format(competition=competition, season_code=season_code) + "?limit=600"
    )
    return sum(1 for game in payload.get("data", []) if game.get("played"))


def euroleague_fallback(league: dict[str, str]) -> pd.DataFrame:
    """Official team averages used only when that RealGM page cannot be read."""
    codes = euroleague_api_codes(league["league_code"], league["season"])
    if codes is None:
        return pd.DataFrame(columns=OUTPUT_COLUMNS)
    competition, season_code = codes
    rows = fetch_euroleague_team_api(competition, season_code)
    frame = annotate(pd.DataFrame(rows), league, "Euroleague API")
    if not frame.empty:
        frame["source_url"] = (
            EUROLEAGUE_TEAM_API.format(competition=competition) + f"?SeasonCode={season_code}"
        )
        return frame
    logs = collect_euro_game_logs(competition, season_code, league["league_code"], league["season"])
    averaged = _averages_from_logs(logs, league)
    if not averaged.empty:
        averaged["source_url"] = EUROLEAGUE_GAMES_URL.format(
            competition=competition, season_code=season_code
        )
    return averaged


def probe_euroleague_site() -> dict[str, object]:
    """Request the Euroleague stats URL from the project brief."""
    try:
        response = _session.get(EUROLEAGUE_PLAYERS_URL, timeout=20)
    except requests.RequestException as exc:
        return {"ok": False, "detail": str(exc)}
    if response.ok and not _is_challenge(response.text):
        frame = parse_stats_document(response.text)
        if not frame.empty:
            return {"ok": True, "rows": len(frame), "document": response.text}
    return {
        "ok": False,
        "status": response.status_code,
        "detail": "Η σελίδα της Euroleague δεν απέδωσε πίνακα ομάδων.",
    }


def _season_not_started(league: dict[str, str]) -> bool:
    """True when the Euroleague feed confirms this competition has no results yet."""
    try:
        played = played_euro_games(league["league_code"], league["season"])
    except Exception:  # noqa: BLE001 - a feed miss is not proof that the season is empty
        return False
    return played == 0


def _report(league: dict[str, str], **fields: object) -> dict[str, object]:
    return {
        "league": league["league_name"],
        "league_code": league["league_code"],
        "season": league["season"],
        "url": league["url"],
        **fields,
    }


def _scrape_one(league: dict[str, str]) -> tuple[pd.DataFrame | None, dict[str, object]]:
    """Scrape one competition. Never raises: the report says what happened."""
    try:
        frame = scrape_league(league)
    except Exception as exc:  # noqa: BLE001 - one league should not abort the rest
        logger.warning("Failed to scrape %s: %s", league["league_name"], exc)
        fallback = pd.DataFrame(columns=OUTPUT_COLUMNS)
        try:
            fallback = euroleague_fallback(league)
        except Exception as fallback_exc:  # noqa: BLE001
            logger.warning("Euroleague API fallback failed for %s: %s", league["league_name"], fallback_exc)
        if not fallback.empty:
            return fallback, _report(
                league,
                ok=True,
                rows=int(len(fallback)),
                note="Εναλλακτική πηγή επειδή ο πίνακας της RealGM δεν διαβάστηκε.",
            )
        if _season_not_started(league):
            return None, _report(league, ok=True, rows=0, empty=True, note="Δεν έχουν παιχτεί αγώνες.")
        return None, _report(league, ok=False, rows=0, error=str(exc))
    if frame.empty:
        return None, _report(league, ok=True, rows=0, empty=True, note="Δεν έχουν παιχτεί αγώνες.")
    return frame, _report(league, ok=True, rows=int(len(frame)))


def scrape_all(
    progress: ProgressCallback | None = None,
    leagues: list[dict[str, str]] | None = None,
    retry_rounds: int = 2,
    retry_wait: float = 45.0,
) -> tuple[pd.DataFrame, list[dict[str, object]]]:
    """Scrape the current season and return one combined DataFrame.

    Leagues with no games yet are reported as empty. They are not filled with
    the previous season. Leagues that fail (rate limit, Cloudflare) are tried
    again after a pause, because a limit that blocks a burst of requests has
    usually lifted a minute later.
    """
    todo = list(leagues if leagues is not None else LEAGUES)
    total = len(todo)
    frames: dict[str, pd.DataFrame] = {}
    reports: dict[str, dict[str, object]] = {}

    def run(batch: list[dict[str, str]], label: str, offset: int = 0) -> None:
        for index, league in enumerate(batch):
            if progress:
                progress(offset + index, total, f"{label} {league['league_name']} ({CURRENT_SEASON})...")
            frame, report = _scrape_one(league)
            reports[league["league_code"]] = report
            if frame is not None:
                frames[league["league_code"]] = frame
            else:
                frames.pop(league["league_code"], None)
            time.sleep(0.25)

    run(todo, "Ανάγνωση")
    for round_number in range(1, retry_rounds + 1):
        failed = [
            league
            for league in todo
            if not reports[league["league_code"]].get("ok")
            and "403" not in str(reports[league["league_code"]].get("error"))
        ]
        if not failed:
            break
        names = ", ".join(league["league_name"] for league in failed)
        logger.info("Retry %s for %s after %.0fs", round_number, names, retry_wait)
        if progress:
            progress(total - len(failed), total, f"Αναμονή πριν την επανάληψη ({len(failed)} πρωταθλήματα)...")
        time.sleep(retry_wait)
        run(failed, "Επανάληψη", total - len(failed))

    _browser.close()
    if progress:
        progress(total, total, "Ολοκληρώθηκε η άντληση")

    ordered_reports = [reports[league["league_code"]] for league in todo]
    ordered_frames = [frames[league["league_code"]] for league in todo if league["league_code"] in frames]
    if not ordered_frames:
        return pd.DataFrame(columns=OUTPUT_COLUMNS), ordered_reports
    return pd.concat(ordered_frames, ignore_index=True), ordered_reports


def _fetch_json(url: str) -> dict:
    """GET a JSON feed, paced, and wait out HTTP 429 (too many requests) instead of failing at once."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": BROWSER_HEADERS["User-Agent"], "Accept": "application/json"},
    )
    for attempt in range(6):
        _pace("euro-api", EURO_API_INTERVAL)
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 5:
                raise
            try:
                pause = float(exc.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                pause = 10.0 * (attempt + 1)
            pause = min(max(pause, 5.0), 90.0)
            logger.info("Euroleague API rate limit, waiting %.0fs", pause)
            time.sleep(pause)
    raise RuntimeError("unreachable")


def _game_row(
    total: dict,
    team_name: str,
    league_code: str,
    season: str,
    round_number: int,
    points_allowed: float | None = None,
    game_code: int | None = None,
) -> dict:
    made = float(total.get("fieldGoalsMadeTotal") or 0)
    attempted = float(total.get("fieldGoalsAttemptedTotal") or 0)
    return {
        "team_name": canonical_team_name(team_name),
        "league_code": league_code,
        "season": season,
        "round_number": round_number,
        "game_code": game_code,
        "points": float(total.get("points") or 0),
        "fgm": made,
        "fga": attempted,
        "tpm": float(total.get("fieldGoalsMade3") or 0),
        "tpa": float(total.get("fieldGoalsAttempted3") or 0),
        "ftm": float(total.get("freeThrowsMade") or 0),
        "fta": float(total.get("freeThrowsAttempted") or 0),
        "orb": float(total.get("offensiveRebounds") or 0),
        "drb": float(total.get("defensiveRebounds") or 0),
        "reb": float(total.get("totalRebounds") or 0),
        "ast": float(total.get("assistances") or 0),
        "stl": float(total.get("steals") or 0),
        "blk": float(total.get("blocksFavour") or 0),
        "tov": float(total.get("turnovers") or 0),
        "pf": float(total.get("foulsCommited") or 0),
        "minutes": float(total.get("timePlayed") or 0) / 60.0,
        "points_allowed": points_allowed,
    }


def collect_euro_game_logs(
    competition: str,
    season_code: str,
    league_code: str,
    season: str,
    workers: int = 1,
    skip_codes: set[int] | None = None,
    max_games: int | None = None,
) -> pd.DataFrame:
    """Per-game team lines for one Euroleague or Eurocup season, in round order.

    Games whose code is in ``skip_codes`` are already stored and are not requested.
    """
    games_payload = _fetch_json(
        EUROLEAGUE_GAMES_URL.format(competition=competition, season_code=season_code) + "?limit=600"
    )
    games = [game for game in games_payload.get("data", []) if game.get("played")]
    if skip_codes:
        games = [game for game in games if game.get("gameCode") not in skip_codes]
    games.sort(key=lambda game: (game.get("round") or 0, game.get("utcDate") or "", game.get("gameCode") or 0))
    if max_games is not None:
        games = games[:max_games]
    attempted = [game.get("gameCode") for game in games]

    def one_game(game: dict) -> list[dict]:
        stats = None
        for attempt in range(3):
            try:
                stats = _fetch_json(
                    EUROLEAGUE_GAME_STATS_URL.format(
                        competition=competition,
                        season_code=season_code,
                        game_code=game["gameCode"],
                    )
                )
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("Game %s failed (%s): %s", game.get("gameCode"), attempt + 1, exc)
                time.sleep(2.0 * (attempt + 1))
        if not stats:
            return []
        prepared = []
        for side in ("local", "road"):
            club = (game.get(side) or {}).get("club") or {}
            total = (stats.get(side) or {}).get("total") or {}
            name = club.get("name") or ""
            if not name or not total:
                continue
            prepared.append((side, str(name), total))
        points = {side: float(total.get("points") or 0) for side, _name, total in prepared}
        opposite = {"local": "road", "road": "local"}
        rows = []
        for side, name, total in prepared:
            allowed = points.get(opposite[side]) if opposite[side] in points else None
            rows.append(
                _game_row(
                    total,
                    name,
                    league_code,
                    season,
                    int(game.get("round") or 0),
                    points_allowed=allowed,
                    game_code=game.get("gameCode"),
                )
            )
        return rows

    ordered: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for game_rows in pool.map(one_game, games):
            ordered.extend(game_rows)

    buckets: dict[str, list[dict]] = defaultdict(list)
    for row in ordered:
        buckets[row["team_name"]].append(row)
    indexed: list[dict] = []
    for team_rows in buckets.values():
        for index, row in enumerate(team_rows, start=1):
            indexed.append({**row, "game_index": index})
    frame = pd.DataFrame(indexed)
    frame.attrs["attempted"] = attempted
    return frame


if __name__ == "__main__":
    from refresh import main

    raise SystemExit(main())
