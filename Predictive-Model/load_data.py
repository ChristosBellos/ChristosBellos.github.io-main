"""Load the games stored in ``live_games.db`` into ONE pandas DataFrame, ready for a model.

This file only reads the database (it never writes to it and never downloads anything).
The games get into the database with ``live_game.py fetch``, one game at a time, for any season:

    python live_game.py fetch --season 2025 --game 12 --no-events
    python live_game.py fetch --season 2026 --game 58 --no-events
    python live_game.py fetch --competition U --season 2025 --game 7 --no-events   # a Eurocup game

Use it from another file or a notebook::

    from load_data import load_game_table
    data = load_game_table()                      # every finished game of every season
    data = load_game_table(seasons=[2025, 2026])  # only these seasons
    data = load_game_table(competitions=["E"])    # only the Euroleague

or look at what is stored::

    python load_data.py

One row = one team in one period of one game (8 rows per game). Columns:

* ``Game ID``, ``Season Code``, ``Competition``, ``Game Code``: which game. The game code repeats
  from season to season (and between Euroleague and Eurocup), so ONLY ``Game ID`` is unique.
  When you split the data into training and test sets, split by ``Game ID``, never by row:
  the 8 rows of a game belong together.
* ``Team``, ``Home`` (1 = home team), ``Period``
* the statistics (PTS, REB, ... FG%, ... TS%, ... ORtg, DRtg); percentages are on the 0-100 scale
* ``Game Result``: 1 if the team of the row won the game, 0 if it lost (always the last column)
"""

from __future__ import annotations

import sqlite3
import warnings
from pathlib import Path
from typing import Iterable

import pandas as pd

from live_game import DEFAULT_DB, TABLE_VERSION, TEAM_STAT_LAYOUT

ID_COLUMNS = ["Game ID", "Season Code", "Competition", "Game Code", "Team", "Home", "Period"]
STAT_COLUMNS = [label for _, label, _ in TEAM_STAT_LAYOUT]
COLUMNS = ID_COLUMNS + STAT_COLUMNS + ["Game Result"]
PERIODS_PER_GAME = 4  # a complete game has this many periods (overtimes are not counted)


def _season_code(value: str | int, competitions: Iterable[str]) -> list[str]:
    """``2025`` -> ``["E2025", "U2025"]`` (one per competition); ``"E2025"`` stays as it is."""
    text = str(value).strip().upper()
    if text[:1].isalpha():
        return [text]
    return [f"{competition}{text[:4]}" for competition in competitions]


def load_game_table(
    db_path: Path | str | None = None,
    *,
    seasons: Iterable[str | int] | None = None,
    competitions: Iterable[str] | None = None,
    finished_only: bool = True,
    complete_only: bool = True,
    include_overtime: bool = False,
) -> pd.DataFrame:
    """The stored game tables of all games (or of the selected ones) as one DataFrame.

    seasons          start years such as ``[2025, 2026]`` (or codes such as ``"E2025"``); default: all
    competitions     ``["E"]`` Euroleague, ``["U"]`` Eurocup; default: both
    finished_only    skip games that were live when last downloaded (their Game Result is empty)
    complete_only    skip games without all 4 periods (the feed was incomplete)
    include_overtime keep the overtime rows too (only present if the games were stored with --overtime)

    Games stored by an earlier version of ``live_game.py`` are skipped with a warning: run
    ``python live_game.py rebuild`` once and they are included. ``frame.attrs["skipped"]`` lists
    what was left out and why.
    """
    path = Path(db_path) if db_path else DEFAULT_DB
    if not path.exists():
        raise FileNotFoundError(f"No database at {path}. Download games first with live_game.py fetch.")
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)  # read only
    connection.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(game_period_table)")}
        if not columns:
            raise RuntimeError("The database has no game tables yet: download a game with live_game.py fetch.")
        if "table_version" not in columns:
            raise RuntimeError(
                "The database was made by an older live_game.py. Run:  python live_game.py rebuild  "
                "(no download needed) and load again."
            )
        stats_sql = ", ".join(f"t.{key} AS [{label}]" for key, label, _ in TEAM_STAT_LAYOUT)
        frame = pd.read_sql_query(
            f"""
            SELECT t.season_code AS [Season Code], g.competition AS [Competition], t.game_code AS [Game Code],
                   t.team_code AS [Team], t.home AS [Home], t.period AS [Period], {stats_sql},
                   t.game_result AS [Game Result], t.table_version AS [_version], g.live AS [_live]
            FROM game_period_table t
            JOIN games g ON g.season_code = t.season_code AND g.game_code = t.game_code
            """,
            connection,
        )
    finally:
        connection.close()

    frame["Game ID"] = frame["Season Code"] + "-" + frame["Game Code"].astype(str)
    skipped: dict[str, list[str]] = {}

    def drop(mask: pd.Series, reason: str) -> None:
        nonlocal frame
        ids = sorted(frame.loc[mask, "Game ID"].unique())
        if ids:
            skipped[reason] = ids
            frame = frame[~frame["Game ID"].isin(ids)]

    if seasons is not None:
        wanted = {code for value in seasons for code in _season_code(value, competitions or ("E", "U"))}
        frame = frame[frame["Season Code"].isin(wanted)]
    if competitions is not None:
        frame = frame[frame["Competition"].isin({str(c).upper() for c in competitions})]

    drop(frame["_version"].fillna(0) != TABLE_VERSION, "stored by an older version (run: python live_game.py rebuild)")
    if finished_only:
        drop((frame["_live"] == 1) | frame["Game Result"].isna(), "not finished (live or level)")
    if not include_overtime:
        frame = frame[frame["Period"] <= PERIODS_PER_GAME]
    if complete_only:
        per_game = frame.groupby("Game ID")["Period"].nunique()
        incomplete = per_game[per_game < PERIODS_PER_GAME].index
        drop(frame["Game ID"].isin(incomplete), f"fewer than {PERIODS_PER_GAME} periods in the feed")

    frame = frame.sort_values(["Season Code", "Game Code", "Home", "Period"], ascending=[True, True, False, True])
    frame = frame[COLUMNS].reset_index(drop=True)
    frame["Game Result"] = frame["Game Result"].astype("Int64")
    frame.attrs["skipped"] = skipped
    for reason, ids in skipped.items():
        warnings.warn(f"{len(ids)} game(s) left out - {reason}: {', '.join(ids[:8])}{' ...' if len(ids) > 8 else ''}",
                      stacklevel=2)
    return frame


def describe(frame: pd.DataFrame) -> str:
    """A short summary of what a loaded table holds."""
    if frame.empty:
        return "No games loaded."
    games = frame.drop_duplicates("Game ID")
    per_season = {key: int(value) for key, value in games.groupby("Season Code")["Game ID"].count().items()}
    rows_per_game = sorted(int(value) for value in frame.groupby("Game ID").size().unique())
    results = {int(key): int(value) for key, value in frame["Game Result"].value_counts().items()}
    return (
        f"{frame.shape[0]} rows, {frame.shape[1]} columns, {games.shape[0]} games\n"
        f"games per season: {per_season}\n"
        f"rows per game: {rows_per_game}\n"
        f"Game Result: {results}"
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Show the games stored in live_games.db as one table.")
    parser.add_argument("--db", default=None, help=f"database file (default {DEFAULT_DB})")
    parser.add_argument("--season", nargs="*", default=None, help="start years, e.g. 2025 2026 (default: all)")
    parser.add_argument("--competition", nargs="*", default=None, choices=["E", "U"], help="E and/or U (default: both)")
    arguments = parser.parse_args()
    table = load_game_table(arguments.db, seasons=arguments.season, competitions=arguments.competition)
    print(describe(table))
    with pd.option_context("display.width", 250, "display.max_columns", 12):
        print(table.head(8))
