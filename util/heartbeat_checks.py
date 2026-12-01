#!/usr/bin/env python3
"""Run every routine check a heartbeat run needs, in order, as one report.

HEARTBEAT.md's Steps 1-4 used to be a dozen separate commands and inline
snippets spread through a 700-line brief, and runs skipped some: on
2026-11-30 the 45-day calendar check and `discover_elections.py` were both
missed, and a just-held election was only followed up because the previous
run's notes happened to mention it. This puts them behind one command so a
run starts from a single report and then spends its judgment on what the
report shows.

It runs, in order, and keeps going past any step that fails:

  1. stats.py (with --save, for Step 7's before/after diff)
  2. check_orgs.py --active --days 180 (the staleness queue, summary only)
  3. sync_events.py (refreshes the ics_feed: caches; writes)
  4. news_checkup.py (the news-intake worklist, written to a file)
  5. check_elections.py
  6. elections held in the last 30 days (removed from elections.yml)
  7. what's on the calendar in the next 45 days (from docs/data/events.json)
  8. discover_elections.py (network; Wikidata leads, not sources)
  9. pre_commit_check.py and check_event_sourcing.py (summary only)

It never commits and never marks the news worklist reviewed: those stay
the run's own decisions. Step 3 writes the iCal caches, as the brief
already asks every run to do.

    python util/heartbeat_checks.py
    python util/heartbeat_checks.py --out-dir /path/to/scratchpad
    python util/heartbeat_checks.py --skip-network   # no sync, no Wikidata
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ELECTIONS = "docs/data/elections.yml"
EVENTS_JSON = os.path.join(ROOT, "docs", "data", "events.json")
HELD_DAYS = 30
WINDOW_DAYS = 45

failures = []


def header(title):
    print(f"\n{'=' * 64}\n  {title}\n{'=' * 64}", flush=True)


def run(title, args, tail=None):
    """Run a util script, printing its output (or the last `tail` lines)."""
    header(title)
    proc = subprocess.run([sys.executable] + args, cwd=ROOT, capture_output=True, text=True)
    lines = (proc.stdout + proc.stderr).rstrip().splitlines()
    if tail and len(lines) > tail:
        print(f"  ... ({len(lines) - tail} lines omitted)")
        lines = lines[-tail:]
    print("\n".join(lines))
    if proc.returncode != 0:
        failures.append(title)
        print(f"\n  !! exited {proc.returncode}")


def _elections_at(spec):
    raw = subprocess.check_output(["git", "show", spec], cwd=ROOT, text=True)
    data = yaml.safe_load(raw)
    return (data.get("elections") if isinstance(data, dict) else data) or []


def held_elections(today=None, days=HELD_DAYS):
    """Entries present in elections.yml `days` ago but gone now, whose
    polling day fell inside that window: elections just held and removed
    under the replacement rule. Read from git history, since a held
    election leaves no trace in the current file."""
    today = today or dt.date.today()
    since = today - dt.timedelta(days=days)
    rev = subprocess.check_output(
        ["git", "rev-list", "-1", f"--before={since}", "HEAD"], cwd=ROOT, text=True).strip()
    if not rev:
        return []
    now = {(str(e.get("date")), e.get("title")) for e in _elections_at(f"HEAD:{ELECTIONS}")}
    held = []
    for e in _elections_at(f"{rev}:{ELECTIONS}"):
        try:
            day = dt.date.fromisoformat(str(e.get("date")))
        except ValueError:
            continue
        if (str(e.get("date")), e.get("title")) not in now and since <= day <= today:
            held.append(e)
    return sorted(held, key=lambda e: str(e.get("date")))


def upcoming_window(events, today=None, days=WINDOW_DAYS):
    """Calendar entries running or starting within the next `days` days."""
    today = today or dt.date.today()
    end = today + dt.timedelta(days=days)
    out = []
    for e in events:
        try:
            start = dt.date.fromisoformat(e["date"])
            last = dt.date.fromisoformat(e.get("end_date") or e["date"])
        except (KeyError, ValueError):
            continue
        if today <= last and start <= end:
            out.append(e)
    return sorted(out, key=lambda e: e["date"])


def report_held():
    header(f"Elections held in the last {HELD_DAYS} days (search each one's results in Step 5)")
    try:
        held = held_elections()
    except (subprocess.CalledProcessError, OSError) as exc:
        failures.append("held elections")
        print(f"  !! could not read git history: {exc}")
        return
    if not held:
        print("  none")
    for e in held:
        print(f"  held: {e.get('date')}  {e.get('country')}  {e.get('title')}")
    if held:
        print("\n  For each: look for the governance-design angle (a new electoral rule's"
              "\n  effect, turnout or informality, a disputed or delayed count), note the"
              "\n  search in Working notes, and check its next date has been added.")


def report_window():
    header(f"On the calendar in the next {WINDOW_DAYS} days")
    if not os.path.exists(EVENTS_JSON):
        print("  docs/data/events.json not found: run `make check-links` (or any mkdocs build)"
              " first, then rerun this script.")
        return
    built = dt.datetime.fromtimestamp(os.path.getmtime(EVENTS_JSON)).date()
    with open(EVENTS_JSON) as f:
        events = json.load(f)
    window = upcoming_window(events)
    print(f"  (from events.json built {built})")
    if not window:
        print("  nothing")
    for e in window:
        span = f"{e['date']}–{e['end_date']}" if e.get("end_date") else e["date"]
        status = f" [{e['date_status']}]" if e.get("date_status") else ""
        print(f"  {span:<23} {e.get('source', ''):<9} {e.get('country') or '':<3} {e.get('title')}{status}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out-dir", default=os.environ.get("TMPDIR", "/tmp"),
                        help="where to write the stats snapshot and news worklist")
    parser.add_argument("--skip-network", action="store_true",
                        help="skip sync_events.py and discover_elections.py")
    args = parser.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    snapshot = os.path.join(args.out_dir, "before.json")
    worklist = os.path.join(args.out_dir, "news-worklist.md")

    run("Landscape stats (snapshot saved for Step 7)", ["util/stats.py", "--save", snapshot], tail=12)
    run("Staleness queue (Step 2)", ["util/check_orgs.py", "--active", "--days", "180"], tail=8)
    if not args.skip_network:
        run("iCal sync (Step 2; writes docs/data/events/)", ["util/sync_events.py"], tail=6)
    run("News intake worklist (Step 2; not marked reviewed)",
        ["util/news_checkup.py", "--out", worklist], tail=4)
    run("Election entries lint", ["util/check_elections.py"], tail=12)
    report_held()
    report_window()
    if not args.skip_network:
        run("Wikidata election leads (not sources; check anything new against a real page)",
            ["util/discover_elections.py"], tail=25)
    run("Structural check (Step 4)", ["util/pre_commit_check.py"], tail=10)
    run("Event sourcing", ["util/check_event_sourcing.py"], tail=6)

    header("Summary")
    print(f"  stats snapshot: {snapshot}  (Step 7: python util/stats.py --diff {snapshot})")
    print(f"  news worklist:  {worklist}")
    print("  Still to do by hand: work the worklist and run news_checkup.py --mark-reviewed,"
          "\n  Step 5's searches (including results for any held election above), and the post.")
    if failures:
        print(f"\n  !! steps that exited non-zero: {', '.join(failures)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
