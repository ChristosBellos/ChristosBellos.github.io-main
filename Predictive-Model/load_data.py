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

    python load_data.py --summary      # only counts: file size, games per season (quick, nothing is loaded)
    python load_data.py                # loads the table and shows its first rows
    python load_data.py --columns      # every column with its data type
    python load_data.py --excel        # save the table as data/live_games.xlsx (or: --excel my_file.xlsx)

To get the table as an Excel file from another file or a notebook (needs openpyxl: pip install openpyxl)::

    from load_data import export_to_excel
    export_to_excel("games.xlsx")                  # every finished game
    export_to_excel("games_2026.xlsx", seasons=[2026])

One row = one period of one game, with both teams (4 rows per game). Columns:

* ``Game ID``, ``Season Code``, ``Competition``, ``Game Code``: which game. The game code repeats
  from season to season (and between Euroleague and Eurocup), so ONLY ``Game ID`` is unique.
  When you split the data into training and test sets, split by ``Game ID``, never by row:
  the 4 rows of a game belong together.
* ``Period``, ``Team_home``, ``Team_away``
* the statistics of that period alone for both teams (PTS_home, PTS_away, ... ORtg_home, ORtg_away);
  percentages are on the 0-100 scale
* the same statistics from the start of the game up to the end of that period, with ``_cum``
  (PTS_cum_home, PTS_cum_away...). Percentages and ratings are computed from the summed counts.
* ``Game Result``: 1 if the home team won, 0 if the away team won (always the last column)
"""

from __future__ import annotations

import sqlite3
import warnings
from pathlib import Path
from typing import Iterable

import pandas as pd

from live_game import DEFAULT_DB, TABLE_NAME, TABLE_VERSION, WIDE_STAT_LAYOUT

ID_COLUMNS = ["Game ID", "Season Code", "Competition", "Game Code", "Period", "Team_home", "Team_away"]
STAT_COLUMNS = [label for _, label, _ in WIDE_STAT_LAYOUT]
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
    what was left out and why. ``frame.attrs["assumed_home"]`` lists the games whose home team could
    not be confirmed (team A is taken as home, which decides the _home/_away columns and Game Result).
    """
    path = Path(db_path) if db_path else DEFAULT_DB
    if not path.exists():
        raise FileNotFoundError(f"No database at {path}. Download games first with live_game.py fetch.")
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)  # read only
    connection.row_factory = sqlite3.Row
    try:
        if not list(connection.execute(f"PRAGMA table_info({TABLE_NAME})")):
            raise RuntimeError(
                "The database has no table with one row per period yet. Run:  python live_game.py rebuild  "
                "(no download needed) and load again."
            )
        stats_sql = ", ".join(f"t.{key} AS [{label}]" for key, label, _ in WIDE_STAT_LAYOUT)
        # from "games", so that a stored game without rows in the table is reported and not silently missing
        frame = pd.read_sql_query(
            f"""
            SELECT g.season_code AS [Season Code], g.competition AS [Competition], g.game_code AS [Game Code],
                   t.period AS [Period], t.team_home AS [Team_home], t.team_away AS [Team_away], {stats_sql},
                   t.game_result AS [Game Result], t.table_version AS [_version], g.live AS [_live],
                   COALESCE(s.source, 'assumed') AS [_home_source]
            FROM games g
            LEFT JOIN {TABLE_NAME} t ON t.season_code = g.season_code AND t.game_code = g.game_code
            LEFT JOIN game_sides s ON s.season_code = g.season_code AND s.game_code = g.game_code
            """,
            connection,
        )
    finally:
        connection.close()
    if frame.empty:
        warnings.warn(f"No games are stored in {path}. If your games are in another copy of the project, "
                      "copy that live_games.db here or pass its path: load_game_table(db_path=...).", stacklevel=2)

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

    drop(frame["_version"].fillna(0) != TABLE_VERSION, "no current game table (run: python live_game.py rebuild)")
    if finished_only:
        drop((frame["_live"] == 1) | frame["Game Result"].isna(), "not finished (live or level)")
    if not include_overtime:
        frame = frame[frame["Period"] <= PERIODS_PER_GAME]
    if complete_only:
        per_game = frame.groupby("Game ID")["Period"].nunique()
        incomplete = per_game[per_game < PERIODS_PER_GAME].index
        drop(frame["Game ID"].isin(incomplete), f"fewer than {PERIODS_PER_GAME} periods in the feed")

    assumed = sorted(frame.loc[frame["_home_source"] == "assumed", "Game ID"].unique())
    frame = frame.sort_values(["Season Code", "Game Code", "Period"])
    frame = frame[COLUMNS].reset_index(drop=True)
    frame = frame.astype({"Period": "int64", "Game Result": "Int64"})
    frame.attrs["skipped"] = skipped
    frame.attrs["assumed_home"] = assumed
    if assumed:
        warnings.warn(f"{len(assumed)} game(s) with an unconfirmed home team (team A taken as home, check Game Result): "
                      f"{', '.join(assumed[:8])}{' ...' if len(assumed) > 8 else ''}", stacklevel=2)
    for reason, ids in skipped.items():
        warnings.warn(f"{len(ids)} game(s) left out - {reason}: {', '.join(ids[:8])}{' ...' if len(ids) > 8 else ''}",
                      stacklevel=2)
    return frame


def export_to_excel(
    excel_path: Path | str | None = None,
    db_path: Path | str | None = None,
    **options,
) -> Path:
    """Save the table of ``load_game_table`` as an .xlsx file and return the path of the file.

    excel_path  where to write; default: next to the database (data/live_games.xlsx). An existing file is replaced.
    db_path     the database to read (default: data/live_games.db)
    options     passed to ``load_game_table``: seasons, competitions, finished_only, complete_only, include_overtime

    One sheet named ``games``, the column names in the first row; values that do not exist are empty cells.
    Read it back anywhere with ``pandas.read_excel("games.xlsx")``. Needs openpyxl.
    """
    path = Path(excel_path) if excel_path else DEFAULT_DB.with_suffix(".xlsx")
    if path.suffix.lower() != ".xlsx":
        raise ValueError(f"The file name must end in .xlsx: {path}")
    frame = load_game_table(db_path, **options)
    if frame.empty:
        raise ValueError("No games to export: the selection is empty.")
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_excel(path, sheet_name="games", index=False, engine="openpyxl", freeze_panes=(1, 0))
    return path


def database_summary(db_path: Path | str | None = None) -> dict:
    """What the database holds, WITHOUT loading the data: file size, games per season, tables, raw JSON size.

    Opens the file read-only and only counts, so it is quick even when the file is large. If the file
    is missing or empty, the result says so.
    """
    path = Path(db_path) if db_path else DEFAULT_DB
    summary: dict = {"path": str(path), "exists": path.exists(), "size_mb": None, "games": 0, "seasons": {}}
    if not path.exists():
        return summary
    summary["size_mb"] = round(path.stat().st_size / 1_048_576, 1)
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = {row["name"] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "games" not in tables:
            return summary
        for row in connection.execute(
            "SELECT season_code, COUNT(*) AS games, SUM(live) AS live FROM games GROUP BY season_code ORDER BY season_code"
        ):
            summary["seasons"][row["season_code"]] = {"games": row["games"], "live": int(row["live"] or 0)}
        summary["games"] = sum(item["games"] for item in summary["seasons"].values())
        if "pbp_events" in tables:
            summary["events"] = connection.execute("SELECT COUNT(*) FROM pbp_events").fetchone()[0]
        if "raw_payloads" in tables:
            summary["raw_payloads_mb"] = round(
                connection.execute("SELECT COALESCE(SUM(LENGTH(payload)), 0) FROM raw_payloads").fetchone()[0] / 1_048_576, 1
            )
        versions: dict = {}
        current = 0
        if TABLE_NAME in tables:
            for row in connection.execute(
                f"SELECT table_version AS v, COUNT(DISTINCT season_code || '-' || game_code) AS n FROM {TABLE_NAME} GROUP BY v"
            ):
                versions[row["v"]] = row["n"]
                current += row["n"]
            summary["games_with_overtime_rows"] = connection.execute(
                f"SELECT COUNT(DISTINCT season_code || '-' || game_code) FROM {TABLE_NAME} WHERE period > 4"
            ).fetchone()[0]
        if summary["games"] > current:
            versions["old"] = summary["games"] - current
        summary["tables_by_version"] = versions
    finally:
        connection.close()
    return summary


def format_summary(summary: dict) -> str:
    """The result of ``database_summary`` as text."""
    if not summary["exists"]:
        return f"No database file at {summary['path']}."
    lines = [f"Database: {summary['path']}", f"File size: {summary['size_mb']} MB"]
    if not summary["games"]:
        lines.append("No games stored (the file is empty, or it is a cloud-only OneDrive copy: "
                     "right-click it and choose 'Always keep on this device').")
        return "\n".join(lines)
    lines.append(f"Games stored: {summary['games']}")
    for season, item in summary["seasons"].items():
        lines.append(f"  {season}: {item['games']} games" + (f" ({item['live']} still marked live)" if item["live"] else ""))
    if "events" in summary:
        lines.append(f"Play-by-play events: {summary['events']}")
    if "raw_payloads_mb" in summary:
        lines.append(f"Raw JSON copies: {summary['raw_payloads_mb']} MB of the file")
    if "tables_by_version" in summary:
        lines.append(f"Games with a game table, by version: {summary['tables_by_version']}  (current = {TABLE_VERSION}; "
                     "'old' = run: python live_game.py rebuild)")
        lines.append(f"Games with overtime rows in the table: {summary.get('games_with_overtime_rows', 0)}")
    return "\n".join(lines)


def column_overview(frame: pd.DataFrame) -> str:
    """Every column of the table: its position, name, data type, number of filled values and an example."""
    if frame.empty:
        return "No games loaded."
    width = max(len(str(name)) for name in frame.columns)
    lines = [f"{'#':>3}  {'column':<{width}}  {'dtype':<8} {'filled':>7}  example"]
    for position, name in enumerate(frame.columns):
        column = frame[name]
        filled = column.notna().sum()
        example = column.dropna().iloc[0] if filled else ""
        if isinstance(example, float):
            example = round(example, 3)
        lines.append(f"{position:>3}  {name:<{width}}  {str(column.dtype):<8} {filled:>3}/{len(column):<3}  {example}")
    return "\n".join(lines)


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
    parser.add_argument("--summary", action="store_true", help="only count what the database holds (no loading)")
    parser.add_argument("--columns", action="store_true", help="print the name and data type of every column")
    parser.add_argument("--excel", nargs="?", const="", default=None, metavar="FILE",
                        help="save the table as an .xlsx file (default: data/live_games.xlsx)")
    arguments = parser.parse_args()
    if arguments.summary:
        print(format_summary(database_summary(arguments.db)))
        raise SystemExit(0)
    if arguments.excel is not None:
        saved = export_to_excel(arguments.excel or None, arguments.db,
                                seasons=arguments.season, competitions=arguments.competition)
        print(f"Saved: {saved.resolve()}")
        raise SystemExit(0)
    table = load_game_table(arguments.db, seasons=arguments.season, competitions=arguments.competition)
    print(f"Database: {Path(arguments.db) if arguments.db else DEFAULT_DB}")
    if arguments.columns:
        print(column_overview(table))
        raise SystemExit(0)
    print(describe(table))
    with pd.option_context("display.width", 250, "display.max_columns", 12):
        print(table.head(8))
