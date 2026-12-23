"""Play-by-play of ONE Euroleague / Eurocup game, saved in its own database.

Standalone: it does not import or touch the existing project and writes to
``data/live_games.db`` (a different file from ``data/basketball.db``).

Examples (run from the project folder)::

    python live_game.py list  --season 2026 --round 12          # find the game code
    python live_game.py fetch --season 2026 --game 48           # one download, saves and prints
    python live_game.py fetch --season 2026 --game 48 --watch 20   # repeat every 20 s until the game ends
    python live_game.py show  --season 2026 --game 48           # print what is stored (--events: every event too)
    python live_game.py fetch --season 2026 --game 48 --inspect # print the raw structure (to check the feed)

Use ``--competition U`` for the Eurocup (default ``E`` = Euroleague).

Sources (public feeds, same family as the ones the project already uses):

* ``https://live.euroleague.net/api/PlayByPlay?gamecode=N&seasoncode=E2026``
* ``https://api-live.euroleague.net/v2/competitions/E/seasons/E2026/games`` (for ``list``)

The box score is not used: the statistics per period are derived from the play-by-play events.
Every download is also kept as raw JSON in the database, so if the feed changes
shape nothing is lost and the tables can be rebuilt from the raw copy.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "live_games.db"

LIVE_API = "https://live.euroleague.net/api"
GAMES_URL = "https://api-live.euroleague.net/v2/competitions/{competition}/seasons/{season_code}/games"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}
MIN_WATCH_SECONDS = 10  # the feed is shared with the official site: never poll faster than this

# Keys of the play-by-play payload that hold the events -> period. The feed spells the fourth
# quarter "ForthQuarter" in places, so both spellings are accepted (compared without case or "_").
PERIOD_KEYS = {
    "firstquarter": 1,
    "secondquarter": 2,
    "thirdquarter": 3,
    "fourthquarter": 4,
    "forthquarter": 4,
    "extratime": 5,
}

STAT_FIELDS = (
    "points", "fgm2", "fga2", "fgm3", "fga3", "ftm", "fta",
    "orb", "drb", "ast", "stl", "tov", "blk", "blk_against", "pf", "fouls_drawn",
)

# play type code -> counters it adds to. In this feed the "A" codes (2FGA, 3FGA, FTA) are MISSED
# attempts, so an attempt is counted by both the "M" and the "A" code. The points counted from
# these codes are checked against the running score written in the play-by-play (``score_check``).
PLAY_EFFECTS: dict[str, tuple[tuple[str, int], ...]] = {
    "2FGM": (("fgm2", 1), ("fga2", 1), ("points", 2)),
    "2FGA": (("fga2", 1),),
    "3FGM": (("fgm3", 1), ("fga3", 1), ("points", 3)),
    "3FGA": (("fga3", 1),),
    "FTM": (("ftm", 1), ("fta", 1), ("points", 1)),
    "FTA": (("fta", 1),),
    "O": (("orb", 1),),
    "D": (("drb", 1),),
    "AS": (("ast", 1),),
    "ST": (("stl", 1),),
    "TO": (("tov", 1),),
    "FV": (("blk", 1),),
    "AG": (("blk_against", 1),),
    "CM": (("pf", 1),),
    "CMT1": (("pf", 1),),
    "RV": (("fouls_drawn", 1),),
}
# Codes that mark structure rather than a statistic: seen, but not "unknown".
STRUCTURE_CODES = {"BP", "EP", "EG", "IN", "OUT", "TOUT", "TOUT_TV", "JB", "TPOF"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    season_code TEXT NOT NULL,
    game_code INTEGER NOT NULL,
    competition TEXT NOT NULL,
    team_a_code TEXT, team_a_name TEXT,
    team_b_code TEXT, team_b_name TEXT,
    live INTEGER NOT NULL DEFAULT 0,
    score_a INTEGER, score_b INTEGER,
    last_period INTEGER,
    events INTEGER NOT NULL DEFAULT 0,
    first_fetched_at TEXT NOT NULL,
    last_fetched_at TEXT NOT NULL,
    PRIMARY KEY (season_code, game_code)
);
CREATE TABLE IF NOT EXISTS pbp_events (
    season_code TEXT NOT NULL,
    game_code INTEGER NOT NULL,
    idx INTEGER NOT NULL,
    number_of_play INTEGER,
    period INTEGER NOT NULL,
    minute INTEGER,
    marker_time TEXT,
    team_code TEXT,
    player_id TEXT,
    player TEXT,
    play_type TEXT,
    play_info TEXT,
    comment TEXT,
    points_a INTEGER,
    points_b INTEGER,
    raw TEXT,
    PRIMARY KEY (season_code, game_code, idx)
);
CREATE TABLE IF NOT EXISTS period_stats (
    season_code TEXT NOT NULL,
    game_code INTEGER NOT NULL,
    period INTEGER NOT NULL,
    team_code TEXT NOT NULL,
    points INTEGER, fgm2 INTEGER, fga2 INTEGER, fgm3 INTEGER, fga3 INTEGER, ftm INTEGER, fta INTEGER,
    orb INTEGER, drb INTEGER, ast INTEGER, stl INTEGER, tov INTEGER,
    blk INTEGER, blk_against INTEGER, pf INTEGER, fouls_drawn INTEGER,
    PRIMARY KEY (season_code, game_code, period, team_code)
);
CREATE TABLE IF NOT EXISTS period_scores (
    season_code TEXT NOT NULL,
    game_code INTEGER NOT NULL,
    period INTEGER NOT NULL,
    score_a INTEGER,
    score_b INTEGER,
    PRIMARY KEY (season_code, game_code, period)
);
CREATE TABLE IF NOT EXISTS raw_payloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_code TEXT NOT NULL,
    game_code INTEGER NOT NULL,
    endpoint TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_game ON raw_payloads (season_code, game_code, endpoint, id);
"""


# ---------------------------------------------------------------- helpers

def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def season_code_for(competition: str, season: str) -> str:
    """``2026`` / ``2026-27`` / ``E2026`` -> ``E2026`` (or ``U2026`` for the Eurocup)."""
    text = str(season).strip().upper()
    if text[:1].isalpha():
        return text
    return f"{competition.upper()}{text[:4]}"


def competition_of(season_code: str) -> str:
    return season_code[:1].upper()


def get(row: Any, *names: str, default: Any = None) -> Any:
    """Case-insensitive lookup of the first present key."""
    if not isinstance(row, dict):
        return default
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return default


def as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def as_int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def to_seconds(value: Any) -> int | None:
    """``"22:34"`` -> 1354; plain numbers are taken as minutes."""
    text = as_text(value)
    if not text:
        return None
    if ":" in text:
        minutes, _, seconds = text.partition(":")
        try:
            return int(minutes) * 60 + int(float(seconds))
        except ValueError:
            return None
    try:
        return int(round(float(text) * 60))
    except ValueError:
        return None


# ---------------------------------------------------------------- download

def fetch_json(url: str, *, retries: int = 5) -> Any:
    """GET a JSON document. Waits out HTTP 429/5xx; an empty body gives ``None``."""
    request = urllib.request.Request(url, headers=HEADERS)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                body = response.read().decode("utf-8-sig").strip()
            return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
                raise
            try:
                pause = float(exc.headers.get("Retry-After", ""))
            except (TypeError, ValueError, AttributeError):
                pause = 5.0 * (attempt + 1)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == retries - 1:
                raise
            pause = 5.0 * (attempt + 1)
        pause = min(max(pause, 2.0), 60.0)
        logger.info("Feed busy, waiting %.0fs", pause)
        time.sleep(pause)
    raise RuntimeError("unreachable")


def live_url(endpoint: str, season_code: str, game_code: int) -> str:
    return f"{LIVE_API}/{endpoint}?gamecode={game_code}&seasoncode={season_code}"


# ---------------------------------------------------------------- parsing

def parse_pbp(payload: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Header facts and the events of a PlayByPlay payload, in game order."""
    if not isinstance(payload, dict):
        raise ValueError("play-by-play payload is not an object")
    meta = {
        "live": bool(get(payload, "Live", default=False)),
        "team_a_name": as_text(get(payload, "TeamA")),
        "team_b_name": as_text(get(payload, "TeamB")),
        "team_a_code": as_text(get(payload, "CodeTeamA")),
        "team_b_code": as_text(get(payload, "CodeTeamB")),
    }
    found: list[tuple[int, str, list]] = []
    ignored: dict[str, int] = {}
    for key, value in payload.items():
        if not (isinstance(value, list) and value and isinstance(value[0], dict)):
            continue
        base = PERIOD_KEYS.get(str(key).lower().replace("_", ""))
        if base is not None:
            found.append((base, str(key), value))
        elif get(value[0], "PLAYTYPE") is not None:
            ignored[str(key)] = len(value)  # looks like events, but we do not know the period
    found.sort(key=lambda item: item[0])  # stable: keeps the payload order inside a period
    meta["period_keys"] = {key: len(value) for _, key, value in found}
    meta["ignored_keys"] = ignored
    events: list[dict[str, Any]] = []
    for base_period, _key, items in found:
        for raw in items:
            if not isinstance(raw, dict):
                continue
            minute = as_int_or_none(get(raw, "MINUTE"))
            period = base_period
            if base_period == 5 and minute is not None and minute > 45:
                period = 5 + (minute - 41) // 5  # each overtime is 5 minutes after minute 40
            events.append(
                {
                    "idx": len(events),
                    "number_of_play": as_int_or_none(get(raw, "NUMBEROFPLAY")),
                    "period": period,
                    "minute": minute,
                    "marker_time": as_text(get(raw, "MARKERTIME")),
                    "team_code": as_text(get(raw, "CODETEAM")),
                    "player_id": as_text(get(raw, "PLAYER_ID")),
                    "player": as_text(get(raw, "PLAYER")),
                    "play_type": as_text(get(raw, "PLAYTYPE")),
                    "play_info": as_text(get(raw, "PLAYINFO")),
                    "comment": as_text(get(raw, "COMMENT")),
                    "points_a": as_int_or_none(get(raw, "POINTS_A")),
                    "points_b": as_int_or_none(get(raw, "POINTS_B")),
                    "raw": json.dumps(raw, ensure_ascii=False),
                }
            )
    return meta, events


# ---------------------------------------------------------------- derived statistics

def derive_period_stats(
    events: list[dict[str, Any]],
) -> tuple[dict[tuple[int, str], dict[str, int]], dict[int, tuple[int | None, int | None]], Counter]:
    """Statistics per (period, team) from the events, the score at the end of each period, unknown codes."""
    stats: dict[tuple[int, str], dict[str, int]] = {}
    scores: dict[int, tuple[int | None, int | None]] = {}
    unknown: Counter = Counter()
    for event in events:
        if event["points_a"] is not None and event["points_b"] is not None:
            scores[event["period"]] = (event["points_a"], event["points_b"])
        code = event["play_type"].upper()
        effects = PLAY_EFFECTS.get(code)
        if effects is None:
            if code and code not in STRUCTURE_CODES:
                unknown[code] += 1
            continue
        team = event["team_code"]
        if not team:
            continue
        bucket = stats.setdefault((event["period"], team), {field: 0 for field in STAT_FIELDS})
        for field, amount in effects:
            bucket[field] += amount
    return stats, scores, unknown


def score_check(
    stats: dict[tuple[int, str], dict[str, int]],
    scores: dict[int, tuple[int | None, int | None]],
    code_a: str,
    code_b: str,
) -> str | None:
    """Warning when the points counted from the events differ from the score the feed itself shows."""
    if not scores or not code_a or not code_b:
        return None
    shown = scores[max(scores)]
    counted = {code_a: 0, code_b: 0}
    for (_, team), values in stats.items():
        if team in counted:
            counted[team] += values["points"]
    if (shown[0], shown[1]) == (counted[code_a], counted[code_b]):
        return None
    return (
        f"Points counted from the events: {counted[code_a]}-{counted[code_b]}; "
        f"score shown by the play-by-play: {shown[0]}-{shown[1]}. "
        "A scoring event is missing or has a code this script does not know."
    )


# ---------------------------------------------------------------- storage

def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else DEFAULT_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    return connection


def _store_raw(connection: sqlite3.Connection, season_code: str, game_code: int, endpoint: str, payload: Any) -> bool:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    last = connection.execute(
        "SELECT sha256 FROM raw_payloads WHERE season_code = ? AND game_code = ? AND endpoint = ? ORDER BY id DESC LIMIT 1",
        (season_code, game_code, endpoint),
    ).fetchone()
    if last is not None and last["sha256"] == digest:
        return False  # nothing changed since the previous download
    connection.execute(
        "INSERT INTO raw_payloads (season_code, game_code, endpoint, fetched_at, sha256, payload) VALUES (?, ?, ?, ?, ?, ?)",
        (season_code, game_code, endpoint, now_utc(), digest, text),
    )
    return True


def save_game(
    connection: sqlite3.Connection,
    season_code: str,
    game_code: int,
    meta: dict[str, Any],
    events: list[dict[str, Any]],
    stats: dict[tuple[int, str], dict[str, int]],
    scores: dict[int, tuple[int | None, int | None]],
) -> None:
    """Replace everything stored for the game with the latest download (one transaction)."""
    stamp = now_utc()
    key = (season_code, game_code)
    with connection:
        for table in ("pbp_events", "period_stats", "period_scores"):
            connection.execute(f"DELETE FROM {table} WHERE season_code = ? AND game_code = ?", key)
        connection.executemany(
            "INSERT INTO pbp_events (season_code, game_code, idx, number_of_play, period, minute, marker_time, team_code,"
            " player_id, player, play_type, play_info, comment, points_a, points_b, raw)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (season_code, game_code, e["idx"], e["number_of_play"], e["period"], e["minute"], e["marker_time"],
                 e["team_code"], e["player_id"], e["player"], e["play_type"], e["play_info"], e["comment"],
                 e["points_a"], e["points_b"], e["raw"])
                for e in events
            ],
        )
        connection.executemany(
            f"INSERT INTO period_stats (season_code, game_code, period, team_code, {', '.join(STAT_FIELDS)})"
            f" VALUES (?, ?, ?, ?, {', '.join('?' * len(STAT_FIELDS))})",
            [(season_code, game_code, period, team, *[values[f] for f in STAT_FIELDS])
             for (period, team), values in sorted(stats.items())],
        )
        connection.executemany(
            "INSERT INTO period_scores (season_code, game_code, period, score_a, score_b) VALUES (?, ?, ?, ?, ?)",
            [(season_code, game_code, period, a, b) for period, (a, b) in sorted(scores.items())],
        )
        last_period = max(scores) if scores else (max((e["period"] for e in events), default=None))
        final = scores[max(scores)] if scores else (None, None)
        existing = connection.execute(
            "SELECT first_fetched_at FROM games WHERE season_code = ? AND game_code = ?", key
        ).fetchone()
        connection.execute(
            "INSERT OR REPLACE INTO games (season_code, game_code, competition, team_a_code, team_a_name, team_b_code,"
            " team_b_name, live, score_a, score_b, last_period, events, first_fetched_at, last_fetched_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (season_code, game_code, competition_of(season_code), meta["team_a_code"], meta["team_a_name"],
             meta["team_b_code"], meta["team_b_name"], int(meta["live"]), final[0], final[1], last_period,
             len(events), existing["first_fetched_at"] if existing else stamp, stamp),
        )


# ---------------------------------------------------------------- one download

def collect_game(
    season_code: str,
    game_code: int,
    db_path: Path | str | None = None,
    *,
    fetcher: Callable[[str], Any] = fetch_json,
    keep_raw: bool = True,
) -> dict[str, Any]:
    """Download the play-by-play of one game and store it. Returns a report."""
    payload = fetcher(live_url("PlayByPlay", season_code, game_code))
    if not payload:
        raise RuntimeError(
            f"No play-by-play for game {game_code} of {season_code}: wrong code, or the game has not started."
        )
    meta, events = parse_pbp(payload)
    stats, scores, unknown = derive_period_stats(events)
    note = score_check(stats, scores, meta["team_a_code"], meta["team_b_code"])

    connection = connect(db_path)
    try:
        save_game(connection, season_code, game_code, meta, events, stats, scores)
        if keep_raw:
            with connection:
                _store_raw(connection, season_code, game_code, "PlayByPlay", payload)
    finally:
        connection.close()
    return {
        "season_code": season_code,
        "game_code": game_code,
        "live": meta["live"],
        "meta": meta,
        "events": len(events),
        "periods": sorted({period for period, _ in stats}),
        "scores": scores,
        "unknown_play_types": dict(unknown),
        "score_note": note,
    }


# ---------------------------------------------------------------- output

def format_period_table(connection: sqlite3.Connection, season_code: str, game_code: int) -> str:
    game = connection.execute(
        "SELECT * FROM games WHERE season_code = ? AND game_code = ?", (season_code, game_code)
    ).fetchone()
    if game is None:
        return "Game not stored."
    names = {game["team_a_code"]: game["team_a_name"], game["team_b_code"]: game["team_b_name"]}
    lines = [
        f"{game['team_a_name']} {game['score_a']} - {game['score_b']} {game['team_b_name']}"
        f"  ({'LIVE' if game['live'] else 'final/not live'}, {game['events']} events, updated {game['last_fetched_at']})",
        f"{'Per':<4}{'Team':<24}{'PTS':>4}{'2P':>8}{'3P':>8}{'FT':>8}{'REB':>5}{'AST':>5}{'STL':>5}{'TO':>4}{'PF':>4}",
    ]
    for row in connection.execute(
        "SELECT * FROM period_stats WHERE season_code = ? AND game_code = ? ORDER BY period, team_code",
        (season_code, game_code),
    ):
        label = period_label(row["period"])
        lines.append(
            f"{label:<4}{str(names.get(row['team_code'], row['team_code']))[:23]:<24}{row['points']:>4}"
            f"{str(row['fgm2']) + '/' + str(row['fga2']):>8}{str(row['fgm3']) + '/' + str(row['fga3']):>8}"
            f"{str(row['ftm']) + '/' + str(row['fta']):>8}{row['orb'] + row['drb']:>5}{row['ast']:>5}"
            f"{row['stl']:>5}{row['tov']:>4}{row['pf']:>4}"
        )
    return "\n".join(lines)


def period_label(period: int) -> str:
    return f"OT{period - 4}" if period > 4 else f"Q{period}"


def format_events(
    connection: sqlite3.Connection,
    season_code: str,
    game_code: int,
    after_idx: int = -1,
) -> tuple[str, int, int]:
    """One line per stored event after ``after_idx``: (text, number of lines, index of the last event)."""
    rows = connection.execute(
        "SELECT * FROM pbp_events WHERE season_code = ? AND game_code = ? AND idx > ? ORDER BY idx",
        (season_code, game_code, after_idx),
    ).fetchall()
    if not rows:
        return "", 0, after_idx
    lines = [f"{'#':>4} {'Per':<4} {'Time':<6} {'Team':<5} {'Player':<24} {'Play':<8} {'Score':<8} Info"]
    for row in rows:
        score = f"{row['points_a']}-{row['points_b']}" if row["points_a"] is not None and row["points_b"] is not None else ""
        info = " ".join(part for part in (row["play_info"], row["comment"]) if part)
        number = row["number_of_play"] if row["number_of_play"] is not None else row["idx"]
        lines.append(
            f"{number:>4} {period_label(row['period']):<4} {row['marker_time'] or '':<6} {row['team_code'] or '':<5} "
            f"{(row['player'] or '')[:23]:<24} {row['play_type'] or '':<8} {score:<8} {info}".rstrip()
        )
    return "\n".join(lines), len(rows), rows[-1]["idx"]


def print_report(
    report: dict[str, Any],
    db_path: Path | str | None,
    *,
    show_events: bool = True,
    after_idx: int = -1,
) -> int:
    """Print the summary and, below it, every event not shown yet. Returns the index of the last event."""
    connection = connect(db_path)
    try:
        print(format_period_table(connection, report["season_code"], report["game_code"]))
        events_text, shown, last_idx = (
            format_events(connection, report["season_code"], report["game_code"], after_idx)
            if show_events else ("", 0, after_idx)
        )
    finally:
        connection.close()
    print(f"\nSaved: {report['events']} play-by-play events.")
    counts = report["meta"].get("period_keys") or {}
    print("Events per period in the feed: " + (", ".join(f"{key} {count}" for key, count in counts.items()) or "none"))
    if report["meta"].get("ignored_keys"):
        print(f"WARNING: event lists with an unknown period were NOT stored: {report['meta']['ignored_keys']}")
    if report["unknown_play_types"]:
        print(f"Play types not counted: {report['unknown_play_types']}")
    if report["score_note"]:
        print(f"WARNING: {report['score_note']}")
    else:
        print("Check: the points counted from the events match the score shown by the play-by-play.")
    if shown:
        label = "Events" if after_idx < 0 else "New events"
        print(f"\n{label} ({shown}):")
        print(events_text)
    return last_idx


def inspect_payloads(season_code: str, game_code: int) -> None:
    """Print the structure of the play-by-play feed, to compare with what this script expects."""
    for endpoint in ("PlayByPlay",):
        url = live_url(endpoint, season_code, game_code)
        print(f"\n=== {url}")
        payload = fetch_json(url)
        if not isinstance(payload, dict):
            print(f"unexpected payload: {type(payload).__name__}")
            continue
        for key, value in payload.items():
            if isinstance(value, list):
                sample = value[0] if value else None
                print(f"{key}: list of {len(value)}  first: {json.dumps(sample, ensure_ascii=False)[:300]}")
            else:
                print(f"{key}: {json.dumps(value, ensure_ascii=False)[:120]}")


def list_games(competition: str, season_code: str, round_number: int | None, day: str | None) -> None:
    payload = fetch_json(GAMES_URL.format(competition=competition, season_code=season_code) + "?limit=600")
    games = (payload or {}).get("data", [])
    rows = []
    for game in games:
        if round_number is not None and game.get("round") != round_number:
            continue
        stamp = str(game.get("utcDate") or "")
        if day and not stamp.startswith(day):
            continue
        local = game.get("local") or {}
        road = game.get("road") or {}
        rows.append((
            stamp, game.get("gameCode"), game.get("round"),
            (local.get("club") or {}).get("name", "?"), (road.get("club") or {}).get("name", "?"),
            local.get("score"), road.get("score"), bool(game.get("played")),
        ))
    rows.sort(key=lambda r: (r[0], r[1] or 0))
    print(f"{'code':>5} {'rnd':>4}  {'date (UTC)':<20} {'home':<30} {'away':<30} result")
    for stamp, code, rnd, home, away, hs, as_, played in rows:
        result = f"{hs}-{as_}" if played and hs is not None else "-"
        print(f"{code!s:>5} {rnd!s:>4}  {stamp[:19]:<20} {home[:29]:<30} {away[:29]:<30} {result}")
    if not rows:
        print("No games found for that selection.")


# ---------------------------------------------------------------- command line

def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Live game collector for the Euroleague and the Eurocup.")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, game: bool = True) -> None:
        p.add_argument("--competition", default="E", choices=["E", "U"], help="E = Euroleague (default), U = Eurocup")
        p.add_argument("--season", required=True, help="start year, e.g. 2026 for 2026-27 (or a code like E2026)")
        if game:
            p.add_argument("--game", required=True, type=int, help="game code")
            p.add_argument("--db", default=None, help=f"database file (default {DEFAULT_DB})")

    p_list = sub.add_parser("list", help="list games of a season to find a game code")
    common(p_list, game=False)
    p_list.add_argument("--round", type=int, default=None)
    p_list.add_argument("--date", default=None, help="only games of this UTC day, YYYY-MM-DD")

    p_fetch = sub.add_parser("fetch", help="download and store one game")
    common(p_fetch)
    p_fetch.add_argument("--watch", type=int, default=0, metavar="SECONDS",
                         help="repeat every N seconds (at least 10) until the game is no longer live")
    p_fetch.add_argument("--no-raw", action="store_true", help="do not keep the raw JSON copies")
    p_fetch.add_argument("--no-events", action="store_true", help="do not list the events one by one (only the summary)")
    p_fetch.add_argument("--inspect", action="store_true", help="only print the structure of the play-by-play feed")

    p_show = sub.add_parser("show", help="print the stored per-period statistics of a game")
    common(p_show)
    p_show.add_argument("--events", action="store_true", help="also list every stored event")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    season_code = season_code_for(args.competition, args.season)
    competition = competition_of(season_code)

    try:
        if args.command == "list":
            list_games(competition, season_code, args.round, args.date)
            return 0
        if args.command == "show":
            connection = connect(args.db)
            try:
                print(format_period_table(connection, season_code, args.game))
                if args.events:
                    print()
                    print(format_events(connection, season_code, args.game)[0] or "No events stored.")
            finally:
                connection.close()
            return 0
        if args.inspect:
            inspect_payloads(season_code, args.game)
            return 0
        interval = max(args.watch, MIN_WATCH_SECONDS) if args.watch else 0
        last_idx = -1  # with --watch only the events that are new since the previous download are listed
        while True:
            report = collect_game(season_code, args.game, args.db, keep_raw=not args.no_raw)
            last_idx = print_report(report, args.db, show_events=not args.no_events, after_idx=last_idx)
            if not interval or not report["live"]:
                if interval:
                    print("The game is not live any more: stopping.")
                return 0
            print(f"\nNext download in {interval} s (Ctrl+C to stop)...\n")
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Failed: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
