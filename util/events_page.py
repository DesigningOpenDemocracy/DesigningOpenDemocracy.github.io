"""
events_page.py — read an org's public events listing page for upcoming events.

For orgs that publish events on a hosted listing page (Humanitix's
`events.humanitix.com/host/<name>`, Eventbrite organiser pages, an org's own
/events/ page) but offer no iCal feed. Most such pages embed each event as
schema.org JSON-LD for search engines, which is what this reads: a machine-
readable statement from the page's own publisher, not text scraped from the
visible layout. A page with no JSON-LD Event data yields nothing, rather than
anything guessed from its markup.

Pure functions only (parse_events_page, normalise_event); the fetching,
robots.txt check, backoff and cache writing live in sync_events.py beside the
iCal sync, which writes the same docs/data/events/<slug>.json cache the
calendar hook reads.

Cached entries carry only what that cache has always carried: date, end_date
(only for a genuine multi-day span, inclusive), title, url.
"""

import html
import json
import re
from datetime import date, timedelta
from urllib.parse import urljoin, urlparse

_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_TIME_RE = re.compile(r"[T ](\d{2}):(\d{2})")


def _types(node):
    t = node.get("@type")
    if isinstance(t, str):
        return [t]
    if isinstance(t, list):
        return [x for x in t if isinstance(x, str)]
    return []


def _is_event(node):
    # Event subtypes (EducationEvent, SocialEvent, BusinessEvent, ...) all end in "Event".
    return any(t == "Event" or t.endswith("Event") for t in _types(node))


def _walk(node):
    """Yield every Event dict inside a JSON-LD value: top-level lists,
    @graph, ItemList elements (ListItem.item), nested mainEntity."""
    if isinstance(node, list):
        for n in node:
            yield from _walk(n)
        return
    if not isinstance(node, dict):
        return
    if _is_event(node):
        yield node
        return
    for key in ("@graph", "itemListElement", "item", "mainEntity", "event", "subEvent"):
        if key in node:
            yield from _walk(node[key])


def _iso_date(val):
    """The calendar date as written in the string, not converted to UTC: an
    event at 18:00+11:00 is on the 9th for the people attending it."""
    m = _DATE_RE.match(str(val or "").strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _has_time(val):
    return bool(_TIME_RE.search(str(val or "")))


def _text(val):
    if isinstance(val, list):
        val = val[0] if val else ""
    return " ".join(html.unescape(str(val or "")).split())


def normalise_event(node, base_url):
    """One JSON-LD Event as a cache entry, or None if it lacks a usable start
    date, a title, or isn't scheduled (cancelled/postponed events are
    dropped — a calendar listing one is worse than missing one)."""
    status = str(node.get("eventStatus") or "")
    if "Cancelled" in status or "Postponed" in status:
        return None
    start = _iso_date(node.get("startDate"))
    title = _text(node.get("name"))
    if not start or not title:
        return None
    url = node.get("url")
    if isinstance(url, list):
        url = url[0] if url else ""
    url = urljoin(base_url, str(url or "").strip()) if url else ""
    if url and urlparse(url).scheme not in ("http", "https"):
        url = ""
    entry = {"date": start.isoformat(), "title": title, "url": url or base_url}
    end = _iso_date(node.get("endDate"))
    if end and end > start:
        # An event ending at or before 04:00 the next day is an evening
        # running past midnight, not a two-day event.
        end_str = str(node.get("endDate"))
        m = _TIME_RE.search(end_str)
        after_midnight_only = (
            end == start + timedelta(days=1)
            and _has_time(end_str)
            and m is not None
            and int(m.group(1)) < 4
        )
        if not after_midnight_only:
            entry["end_date"] = end.isoformat()
    return entry


def parse_events_page(page_html, base_url, today, horizon_days=365):
    """Upcoming events found as JSON-LD on a listing page, sorted by date.

    An event is kept while it is still current (its end date, or its start for
    a one-day event, is today or later) and starts within `horizon_days`.
    Duplicates (the same date and URL listed twice on a page) collapse.
    Malformed JSON-LD blocks are skipped one by one rather than failing the page.
    """
    out, seen = [], set()
    for m in _LD_RE.finditer(page_html or ""):
        try:
            data = json.loads(html.unescape(m.group(1)) if "&quot;" in m.group(1) else m.group(1))
        except (ValueError, TypeError):
            continue
        for node in _walk(data):
            e = normalise_event(node, base_url)
            if not e:
                continue
            start = date.fromisoformat(e["date"])
            last = date.fromisoformat(e.get("end_date", e["date"]))
            if last < today or (start - today).days > horizon_days:
                continue
            key = (e["date"], e["url"])
            if key in seen:
                continue
            seen.add(key)
            out.append(e)
    out.sort(key=lambda e: (e["date"], e["title"]))
    return out
