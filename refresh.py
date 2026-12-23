"""One refresh for everything: database, game logs, opponents, ratings and the site file.

Run from VS Code (Tasks: Run Task) or with ``python refresh.py``. The
Streamlit button calls the same ``run_refresh``, so both paths always do the
same work.

Exit code: 0 everything updated, 10 some competitions could not be read (their
stored numbers were kept and the site was still published), 2 the refresh or
the publish itself failed. Any other code (1 is what Python uses for an
unhandled error) means the program crashed.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from database import (
    init_db,
    list_league_status,
    record_league_status,
    refresh_advanced_stats,
    upsert_team_stats,
)
from export_web import OUTPUT, write_payload
from schedule import refresh_schedule
from scraper import (
    CURRENT_SEASON,
    LEAGUES,
    ProgressCallback,
    refresh_euro_game_logs,
    refresh_played_opponents,
    scrape_all,
)

logger = logging.getLogger(__name__)

StepFn = Callable[[], object]


def _age(stamp: str | None) -> str:
    if not stamp:
        return "δεν υπάρχουν αποθηκευμένα δεδομένα"
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    delta = datetime.now(timezone.utc) - then
    days = delta.days
    if days >= 1:
        return f"αποθηκευμένα δεδομένα από {stamp[:10]} ({days} ημ. πριν)"
    return f"αποθηκευμένα δεδομένα από {stamp[:16].replace('T', ' ')} UTC"


def run_refresh(
    progress: ProgressCallback | None = None,
    *,
    only: list[str] | None = None,
    game_logs: bool = True,
    schedule: bool = True,
    reread_schedule: bool = False,
    publish: bool = True,
    db_path: Path | str | None = None,
    site_file: Path | None = None,
    retry_wait: float = 45.0,
) -> dict[str, object]:
    """Scrape, store and publish. Each step is isolated so one failure cannot skip the rest."""
    init_db(db_path)
    leagues = [league for league in LEAGUES if not only or league["league_code"] in only]
    frame, reports = scrape_all(progress, leagues=leagues, retry_wait=retry_wait)
    failed = [report for report in reports if not report.get("ok")]

    errors: dict[str, str] = {}
    saved = upsert_team_stats(frame, db_path, leagues_failed=len(failed)) if not frame.empty else 0
    record_league_status(reports, db_path)

    steps: list[tuple[str, StepFn]] = []
    if schedule:
        # Domestic results come first: opponents and points allowed are built from them.
        steps.append(("schedule", lambda: refresh_schedule(CURRENT_SEASON, db_path, progress, force=reread_schedule)))
    steps.append(("opponents", lambda: refresh_played_opponents(CURRENT_SEASON, db_path)))
    if game_logs:
        steps.append(("game_logs", lambda: refresh_euro_game_logs(CURRENT_SEASON, db_path)))
    steps.append(("advanced", lambda: refresh_advanced_stats(db_path)))

    details: dict[str, object] = {}
    for name, step in steps:
        if progress:
            progress(len(leagues), len(leagues), f"Ενημέρωση: {name}...")
        try:
            details[name] = step()
        except Exception as exc:  # noqa: BLE001 - keep going, publish what the database holds
            logger.warning("Step %s failed: %s", name, exc)
            errors[name] = str(exc)

    published: Path | None = None
    publish_error: str | None = None
    if publish:
        try:
            published = write_payload(site_file or OUTPUT, db_path)
        except Exception as exc:  # noqa: BLE001
            publish_error = str(exc)
            errors["publish"] = publish_error

    status = list_league_status(CURRENT_SEASON, db_path)
    return {
        "saved": saved,
        "reports": reports,
        "failed": failed,
        "details": details,
        "errors": errors,
        "published": published,
        "publish_error": publish_error,
        "status": status,
    }


def print_summary(result: dict[str, object]) -> None:
    reports: list[dict[str, object]] = result["reports"]  # type: ignore[assignment]
    status: dict[str, dict[str, object]] = result["status"]  # type: ignore[assignment]
    print()
    print("=== Αποτέλεσμα ανανέωσης ===")
    for report in reports:
        code = str(report.get("league_code"))
        if report.get("ok"):
            note = report.get("note") or ""
            print(f"OK    {report.get('league')}: {report.get('rows', 0)} ομάδες {note}".rstrip())
        else:
            stored = _age((status.get(code) or {}).get("last_ok_at"))  # type: ignore[arg-type]
            print(f"FAIL  {report.get('league')}: {str(report.get('error'))[:160]}")
            print(f"      Διατηρήθηκαν τα παλιά νούμερα ({stored}).")
    details: dict[str, object] = result["details"]  # type: ignore[assignment]
    print()
    print(f"Γραμμές στατιστικών που αποθηκεύτηκαν: {result['saved']}")
    if isinstance(details.get("schedule"), dict):
        info = details["schedule"]
        print(
            f"Πρόγραμμα αγώνων: {info['days']} ημέρες διαβάστηκαν, {info['games']} εγχώριοι αγώνες"
            + (f", {info['failed_days']} ημέρες απέτυχαν (θα ξαναδοκιμαστούν)" if info["failed_days"] else "")
        )
        if info.get("stopped_early"):
            print(
                f"ΠΡΟΣΟΧΗ: το πρόγραμμα σταμάτησε νωρίς μετά από συνεχόμενες αποτυχίες· "
                f"απομένουν {info['remaining_days']} ημέρες. Η RealGM μπλοκάρει; Δες REALGM_BROWSER=1."
            )
    if "opponents" in details:
        print(f"Αντίπαλοι που αποθηκεύτηκαν (Ευρώπη και εγχώρια): {details['opponents']}")
    if "game_logs" in details:
        added = details["game_logs"]
        print(f"Νέοι αγώνες στο αρχείο αγώνων: {added}")
    advanced = details.get("advanced")
    if isinstance(advanced, dict):
        print(
            f"Γραμμές με ratings: {advanced.get('advanced_rows')}, με πόντους αντιπάλου: "
            f"{advanced.get('opponent_rows')} (Ευρώπη) + {advanced.get('schedule_rows')} (εγχώρια)"
        )
        missing = [str(item) for item in advanced.get("schedule_unmatched") or []]
        if missing:
            print(f"Χωρίς πόντους αντιπάλου (λείπουν αγώνες από το πρόγραμμα): {len(missing)}")
            for item in missing[:40]:
                print(f"      {item}")
    for name, message in (result["errors"] or {}).items():  # type: ignore[union-attr]
        print(f"ΣΦΑΛΜΑ στο βήμα '{name}': {message}")
    if result["published"]:
        print(f"Το site ενημερώθηκε: {Path(str(result['published'])).name}")


def exit_code(result: dict[str, object]) -> int:
    errors: dict[str, str] = result["errors"]  # type: ignore[assignment]
    failed: list[object] = result["failed"]  # type: ignore[assignment]
    reports: list[object] = result["reports"]  # type: ignore[assignment]
    if "publish" in errors or (failed and len(failed) == len(reports)):
        return 2
    if failed or errors:
        return 10
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Refresh stats, database and site file.")
    parser.add_argument("--only", help="comma separated league codes, e.g. euroleague,greek_a1")
    parser.add_argument("--no-logs", action="store_true", help="skip the per-game Euroleague/Eurocup download")
    parser.add_argument("--no-schedule", action="store_true", help="skip reading the domestic game schedule")
    parser.add_argument(
        "--reread-schedule",
        action="store_true",
        help="read every schedule day again (once, after a new league such as the Champions League is added)",
    )
    parser.add_argument("--no-publish", action="store_true", help="do not rewrite stats-data.json")
    parser.add_argument("--retry-wait", type=float, default=45.0, help="seconds before failed leagues are retried")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    only = [code.strip() for code in args.only.split(",") if code.strip()] if args.only else None

    def show(done: int, total: int, label: str) -> None:
        print(f"[{done}/{total}] {label}", flush=True)

    try:
        result = run_refresh(
            show,
            only=only,
            game_logs=not args.no_logs,
            schedule=not args.no_schedule,
            reread_schedule=args.reread_schedule,
            publish=not args.no_publish,
            retry_wait=args.retry_wait,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Η ανανέωση απέτυχε: {exc}")
        return 2
    print_summary(result)
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
