"""
sync_events.py — fetch org iCal feeds and cache upcoming events for the site calendar.

For every org with `ics_feed:` set, fetches the feed and writes future events
(DTSTART >= today) to docs/data/events/<slug>.json. This cache is what
hooks/calendar_export.py reads at build time — the build itself never makes
network calls, only this script does, same division of labour as
check_rss.py's activity checks.

Orgs with `events_page:` (a hosted listing page with no iCal feed, e.g. a Humanitix
host page) are read the same way by util/events_page.py, which takes the
schema.org Event data the page publishes. That path is politer than the iCal one
because the pages are other people's web pages rather than feeds built to be
polled: robots.txt is honoured, a page is read at most once every
PAGE_MIN_DAYS days, and a failing page backs off on util/backoff.py's schedule
(state in docs/data/events-page-state.json, committed). `--force` skips the
schedule. An org with both fields gets the union, de-duplicated.

Usage:
  python util/sync_events.py                  # sync all active orgs with ics_feed: / events_page:
  python util/sync_events.py --all             # include inactive orgs
  python util/sync_events.py --slug g0v        # single org
  python util/sync_events.py --dry-run         # print results without writing
  python util/sync_events.py --max-events 15   # cap events written per org (default 15)
  python util/sync_events.py --horizon-days 365  # only keep events this many days out (default 365)
"""

import argparse
import glob
import json
import os
import re
import sys
from datetime import date, datetime, timedelta

import requests
from requests.exceptions import RequestException

sys.path.insert(0, os.path.dirname(__file__))
import backoff  # noqa: E402
import events_page  # noqa: E402
import robots_check  # noqa: E402

try:
    import frontmatter
except ImportError:
    frontmatter = None

DOCS_DIR = os.path.join(os.path.dirname(__file__), "..", "docs")
ORGS_DIR = os.path.join(DOCS_DIR, "organisations")
OUT_DIR = os.path.join(DOCS_DIR, "data", "events")
SKIP_FILES = {"index.md"}
USER_AGENT = "DOD-ICS-Reader/1.0 (democracy wiki)"
PAGE_USER_AGENT = "DOD-Events-Reader/1.0 (designingopendemocracy.com)"
STATE_PATH = os.path.join(DOCS_DIR, "data", "events-page-state.json")
PAGE_MIN_DAYS = 6          # weekly cron, with a day's slack
MAX_PAGE_BYTES = 3_000_000  # a listing page; anything bigger is not one


def parse_ical_date(val):
    """Parse a DTSTART value (YYYYMMDD or YYYYMMDDThhmmss) to a date."""
    if not val:
        return None
    val = val.strip()
    try:
        return datetime.strptime(val[:8], "%Y%m%d").date()
    except ValueError:
        return None


def parse_events(text, today, horizon_days):
    """Parse VEVENTs from raw iCal text, returning future events within the horizon.

    Returns a list of {"date": iso-str, "end_date": iso-str or omitted, "title": str,
    "url": str} sorted ascending. "end_date" is only included for genuine multi-day
    spans — per RFC 5545 §3.6.1, DTEND on an all-day VEVENT is exclusive (the day
    *after* the event ends), so a normal single-day event has DTEND = DTSTART + 1
    day and would misreport as a 2-day span if taken literally.
    """
    # Unfold continuation lines per RFC 5545 §3.1
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n[ \t]", "", text)

    events = []
    in_vevent = False
    start = end = summary = url = None

    for line in text.split("\n"):
        if line == "BEGIN:VEVENT":
            in_vevent = True
            start = end = summary = url = None
        elif line == "END:VEVENT":
            if in_vevent and start:
                d = parse_ical_date(start)
                if d and d >= today and (d - today).days <= horizon_days:
                    entry = {
                        "date": d.isoformat(),
                        "title": summary or "Untitled event",
                        "url": url or "",
                    }
                    end_d = parse_ical_date(end)
                    if end_d:
                        inclusive_end = end_d - timedelta(days=1)
                        if inclusive_end > d:
                            entry["end_date"] = inclusive_end.isoformat()
                    events.append(entry)
            in_vevent = False
        elif in_vevent:
            if line.startswith("DTSTART"):
                start = line.split(":", 1)[-1].strip()
            elif line.startswith("DTEND"):
                end = line.split(":", 1)[-1].strip()
            elif line.startswith("SUMMARY:"):
                summary = line[8:].strip()
            elif line.startswith("URL:"):
                url = line[4:].strip()

    events.sort(key=lambda e: e["date"])
    return events


def load_orgs(include_inactive, only_slug):
    orgs = []
    for path in sorted(glob.glob(os.path.join(ORGS_DIR, "*.md"))):
        if os.path.basename(path) in SKIP_FILES:
            continue
        slug = os.path.basename(path)[:-3]
        if only_slug and slug != only_slug:
            continue
        post = frontmatter.load(path)
        m = post.metadata
        if not m.get("ics_feed") and not m.get("events_page"):
            continue
        if not include_inactive and m.get("status") != "active":
            continue
        orgs.append({"slug": slug, "title": m.get("title", slug), "ics_feed": m.get("ics_feed"),
                     "events_page": m.get("events_page")})
    return orgs


def load_state(path=STATE_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state, path=STATE_PATH):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def page_due(rec, today, force=False):
    """(due, reason). A page is read when never read, or its last successful
    read is PAGE_MIN_DAYS old, and not while a failure is backing off."""
    if force:
        return True, ""
    rec = rec or {}
    if backoff.backing_off(rec.get("failing"), today):
        return False, f"failing, next try {backoff.next_try(rec['failing']).isoformat()}"
    last = backoff.as_date(rec.get("checked"))
    if last and (today - last).days < PAGE_MIN_DAYS:
        return False, f"read {last.isoformat()}"
    return True, ""


def fetch_page(url, session, timeout):
    """(html, error). Honours robots.txt; streams with a size cap."""
    try:
        if not robots_check.robots_allowed(url, PAGE_USER_AGENT, timeout=timeout, session=session):
            return None, "ROBOTS_DISALLOWED"
        r = session.get(url, timeout=timeout, stream=True,
                        headers={"User-Agent": PAGE_USER_AGENT})
        if r.status_code >= 400:
            return None, f"HTTP_{r.status_code}"
        body = b""
        for chunk in r.iter_content(65536):
            body += chunk
            if len(body) > MAX_PAGE_BYTES:
                return None, "TOO_LARGE"
        return body.decode(r.encoding or "utf-8", errors="replace"), None
    except RequestException:
        return None, "NETWORK_ERROR"


def merge_events(*lists):
    """Union of event lists, de-duplicated on (date, url) (or date and title
    when there is no url), sorted by date."""
    out, seen = [], set()
    for lst in lists:
        for e in lst:
            key = (e["date"], e.get("url") or e["title"])
            if key not in seen:
                seen.add(key)
                out.append(e)
    out.sort(key=lambda e: e["date"])
    return out


def should_write(events, out_path):
    """Whether to write an org's cache file. An empty list is only worth
    writing over an existing file (to clear events that have since passed or
    been removed); creating a new file holding `[]` just adds clutter, since
    the calendar treats a missing cache the same as an empty one."""
    return bool(events) or os.path.exists(out_path)


def _cached(path):
    """Events already cached for an org that are still upcoming, or []."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    today = date.today().isoformat()
    return [e for e in data if isinstance(e, dict)
            and e.get("date") and e.get("title")
            and (e.get("end_date") or e["date"]) >= today]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--all", action="store_true", help="include inactive orgs")
    ap.add_argument("--slug", help="sync a single org by slug")
    ap.add_argument("--dry-run", action="store_true", help="print results without writing")
    ap.add_argument("--max-events", type=int, default=15, help="max events to cache per org")
    ap.add_argument("--horizon-days", type=int, default=365, help="only keep events this many days out")
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--force", action="store_true",
                    help="read events_page: pages now, ignoring the weekly schedule and backoff")
    args = ap.parse_args()

    if frontmatter is None:
        print("python-frontmatter is required (pip install python-frontmatter)", file=sys.stderr)
        sys.exit(1)

    orgs = load_orgs(args.all, args.slug)
    if not orgs:
        print("No orgs with ics_feed: or events_page: found.")
        return

    today = date.today()
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    if not args.dry_run:
        os.makedirs(OUT_DIR, exist_ok=True)

    state = load_state()
    state_dirty = False

    for org in orgs:
        print(f"{org['slug']:35s} … ", end="", flush=True)
        out_path = os.path.join(OUT_DIR, f"{org['slug']}.json")
        ical, page = None, None

        if org["ics_feed"]:
            try:
                r = session.get(org["ics_feed"], timeout=args.timeout)
                r.raise_for_status()
                ical = parse_events(r.text, today, args.horizon_days)
            except RequestException as e:
                print(f"fetch failed ({e})", end="  ")

        if org["events_page"]:
            rec = state.get(org["slug"], {})
            due, why = page_due(rec, today, args.force)
            if not due:
                print(f"events_page skipped ({why})", end="  ")
            else:
                body, err = fetch_page(org["events_page"], session, args.timeout)
                if err:
                    print(f"events_page failed ({err})", end="  ")
                    rec["failing"] = backoff.record_failure(rec.get("failing"), err, today)
                else:
                    page = events_page.parse_events_page(
                        body, org["events_page"], today, args.horizon_days)
                    rec["checked"] = today.isoformat()
                    rec.pop("failing", None)
                state[org["slug"]] = rec
                state_dirty = True

        if ical is None and page is None:
            print("nothing fetched")
            continue

        if page is not None and ical is None and org["ics_feed"]:
            # The feed failed this run; keep what's cached rather than
            # overwriting it with the page alone.
            ical = _cached(out_path)
        elif ical is not None and page is None and org["events_page"]:
            # The page wasn't read this run (not due, or failing); the cache
            # may hold its events, so don't drop them.
            page = _cached(out_path)

        events = merge_events(ical or [], page or [])[: args.max_events]
        if not events:
            print("no upcoming events")
        else:
            print(f"{len(events)} upcoming event(s)")
        if args.dry_run:
            for e in events:
                print(f"    {e['date']}  {e['title']}")
        elif should_write(events, out_path):
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(events, f, ensure_ascii=False, indent=2)

    if state_dirty and not args.dry_run:
        save_state(state)


if __name__ == "__main__":
    main()
