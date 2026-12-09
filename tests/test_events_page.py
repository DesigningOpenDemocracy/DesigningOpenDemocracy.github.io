#!/usr/bin/env python3
"""Regression tests for the events_page: scraper (util/events_page.py), its
schedule in util/sync_events.py, and the calendar hook's de-duplication of
synced events against curated ones.

Offline: pages are inline fixtures, the network is never touched. Run with:

    python -m unittest discover tests
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "util"))
sys.path.insert(0, os.path.join(ROOT, "hooks"))

import events_page as ep  # noqa: E402
import sync_events as se  # noqa: E402
import calendar_export as ce  # noqa: E402

TODAY = date(2026, 12, 9)
BASE = "https://events.humanitix.com/host/example"


def page(*blocks):
    return "<html><head>" + "".join(
        f'<script type="application/ld+json">{json.dumps(b)}</script>' for b in blocks
    ) + "</head><body></body></html>"


def ev(name="A talk", start="2026-12-20T18:00:00+1100", end=None, url="https://events.humanitix.com/a-talk", **kw):
    d = {"@type": "Event", "name": name, "startDate": start, "url": url}
    if end:
        d["endDate"] = end
    d.update(kw)
    return d


def item_list(*events):
    return {"@context": "https://schema.org", "@type": "ItemList",
            "itemListElement": [{"@type": "ListItem", "position": i, "item": e}
                                for i, e in enumerate(events)]}


class ParseTests(unittest.TestCase):
    def parse(self, *blocks, **kw):
        return ep.parse_events_page(page(*blocks), BASE, TODAY, **kw)

    def test_humanitix_itemlist_shape(self):
        # The real shape of events.humanitix.com/host/<name>, including the
        # unrelated ProfilePage block that precedes it.
        out = self.parse({"@type": "ProfilePage", "mainEntity": {"@type": "Organization"}},
                         item_list(ev("DRW 10th Birthday Party", "2026-12-09T18:00:00+1100",
                                      "2026-12-09T21:00:00+1100",
                                      "https://events.humanitix.com/drw-10th")))
        self.assertEqual(out, [{"date": "2026-12-09", "title": "DRW 10th Birthday Party",
                                "url": "https://events.humanitix.com/drw-10th"}])

    def test_date_is_the_local_date_not_utc(self):
        # 08:00 on the 10th in +11:00 is the 9th in UTC; attendees live the 10th.
        out = self.parse(ev(start="2026-12-10T08:00:00+1100"))
        self.assertEqual(out[0]["date"], "2026-12-10")

    def test_top_level_list_graph_and_event_subtypes(self):
        out = self.parse([ev("One", url="https://e.org/1")],
                         {"@graph": [{**ev("Two", url="https://e.org/2"), "@type": "EducationEvent"}]})
        self.assertEqual([e["title"] for e in out], ["One", "Two"])

    def test_multi_day_event_gets_inclusive_end_date(self):
        out = self.parse(ev(start="2026-12-20", end="2026-12-22"))
        self.assertEqual(out[0]["end_date"], "2026-12-22")

    def test_evening_running_past_midnight_is_not_two_days(self):
        out = self.parse(ev(start="2026-12-20T20:00:00+1100", end="2026-12-21T01:00:00+1100"))
        self.assertNotIn("end_date", out[0])

    def test_next_day_afternoon_end_is_two_days(self):
        out = self.parse(ev(start="2026-12-20T20:00:00+1100", end="2026-12-21T15:00:00+1100"))
        self.assertEqual(out[0]["end_date"], "2026-12-21")

    def test_cancelled_and_postponed_dropped(self):
        out = self.parse(ev("Gone", eventStatus="https://schema.org/EventCancelled"),
                         ev("Later", eventStatus="https://schema.org/EventPostponed"),
                         ev("Kept", eventStatus="https://schema.org/EventScheduled",
                            url="https://e.org/kept"))
        self.assertEqual([e["title"] for e in out], ["Kept"])

    def test_past_events_dropped_but_running_multiday_kept(self):
        out = self.parse(ev("Past", "2026-12-01"),
                         ev("Running", "2026-12-07", "2026-12-12", "https://e.org/running"),
                         ev("Today", "2026-12-09", url="https://e.org/today"))
        self.assertEqual([e["title"] for e in out], ["Running", "Today"])

    def test_horizon(self):
        out = self.parse(ev("Far", "2028-01-01"), horizon_days=365)
        self.assertEqual(out, [])

    def test_duplicates_collapse_and_sort(self):
        out = self.parse(item_list(ev("B", "2026-12-25", url="https://e.org/b"),
                                   ev("A", "2026-12-15", url="https://e.org/a"),
                                   ev("A", "2026-12-15", url="https://e.org/a")))
        self.assertEqual([e["title"] for e in out], ["A", "B"])

    def test_relative_url_resolved_and_missing_url_falls_back_to_page(self):
        out = self.parse(ev("Rel", url="/events/rel"), ev("None", "2026-12-21", url=None))
        self.assertEqual(out[0]["url"], "https://events.humanitix.com/events/rel")
        self.assertEqual(out[1]["url"], BASE)

    def test_non_http_url_not_kept(self):
        out = self.parse(ev(url="javascript:alert(1)"))
        self.assertEqual(out[0]["url"], BASE)

    def test_entities_and_whitespace_in_title(self):
        out = self.parse(ev("Citizens &amp; Juries \n  night"))
        self.assertEqual(out[0]["title"], "Citizens & Juries night")

    def test_bad_blocks_skipped_not_fatal(self):
        html = ('<script type="application/ld+json">{not json</script>'
                + page(ev("Good", url="https://e.org/g")))
        self.assertEqual(len(ep.parse_events_page(html, BASE, TODAY)), 1)

    def test_missing_title_or_date_skipped_and_page_without_ld_is_empty(self):
        self.assertEqual(self.parse(ev("", url="https://e.org/x"), ev("No date", start="soon")), [])
        self.assertEqual(ep.parse_events_page("<html><p>Events</p></html>", BASE, TODAY), [])
        self.assertEqual(ep.parse_events_page(None, BASE, TODAY), [])


class ScheduleTests(unittest.TestCase):
    def test_never_read_is_due(self):
        self.assertTrue(se.page_due({}, TODAY)[0])

    def test_recent_read_not_due_old_read_due(self):
        self.assertFalse(se.page_due({"checked": "2026-12-05"}, TODAY)[0])
        self.assertTrue(se.page_due({"checked": "2026-12-03"}, TODAY)[0])

    def test_failure_backs_off_and_force_overrides(self):
        failing = {"error": "HTTP_404", "since": "2026-12-08", "count": 1, "last": "2026-12-08"}
        self.assertFalse(se.page_due({"failing": failing}, TODAY)[0])
        self.assertTrue(se.page_due({"failing": failing}, TODAY, force=True)[0])
        self.assertTrue(se.page_due({"failing": failing}, date(2026, 12, 16))[0])

    def test_state_roundtrip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            self.assertEqual(se.load_state(p), {})
            se.save_state({"x": {"checked": "2026-12-09"}}, p)
            self.assertEqual(se.load_state(p), {"x": {"checked": "2026-12-09"}})
            with open(p, "w") as f:
                f.write("garbage")
            self.assertEqual(se.load_state(p), {})


class MergeTests(unittest.TestCase):
    def test_union_dedupes_on_date_and_url(self):
        a = [{"date": "2026-12-20", "title": "Talk", "url": "https://e.org/t"}]
        b = [{"date": "2026-12-20", "title": "Talk (page)", "url": "https://e.org/t"},
             {"date": "2026-12-10", "title": "Other", "url": "https://e.org/o"}]
        out = se.merge_events(a, b)
        self.assertEqual([e["title"] for e in out], ["Other", "Talk"])

    def test_cached_keeps_only_upcoming(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.json")
            future = "2999-01-01"
            with open(p, "w") as f:
                json.dump([{"date": "2000-01-01", "title": "Old", "url": ""},
                           {"date": future, "title": "New", "url": ""}], f)
            self.assertEqual([e["title"] for e in se._cached(p)], ["New"])
            self.assertEqual(se._cached(os.path.join(d, "none.json")), [])


class ShouldWriteTests(unittest.TestCase):
    def test_events_always_written(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(se.should_write([{"date": "2026-12-20", "title": "T"}],
                                            os.path.join(d, "new.json")))

    def test_empty_not_written_when_no_file_exists(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(se.should_write([], os.path.join(d, "new.json")))

    def test_empty_overwrites_an_existing_file_to_clear_old_events(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "old.json")
            with open(p, "w") as f:
                f.write('[{"date": "2020-01-01", "title": "Gone"}]')
            self.assertTrue(se.should_write([], p))


class CalendarDedupeTests(unittest.TestCase):
    def e(self, slug="drw", d="2026-12-09", title="Party", url="https://events.humanitix.com/p"):
        return {"org_slug": slug, "date": d, "title": title, "url": url}

    def test_synced_copy_of_curated_event_dropped(self):
        manual = [self.e()]
        synced = [self.e(url="http://www.events.humanitix.com/p/?utm_source=x#top", title="Different")]
        self.assertEqual(ce._drop_duplicate_synced(manual, synced), [])

    def test_different_org_date_or_page_kept(self):
        manual = [self.e()]
        synced = [self.e(slug="other"), self.e(d="2026-12-10"),
                  self.e(url="https://events.humanitix.com/q", title="Party")]
        self.assertEqual(len(ce._drop_duplicate_synced(manual, synced)), 3)

    def test_without_urls_title_decides(self):
        manual = [self.e(url="")]
        self.assertEqual(ce._drop_duplicate_synced(manual, [self.e(url="", title=" party ")]), [])
        self.assertEqual(len(ce._drop_duplicate_synced(manual, [self.e(url="", title="Other")])), 1)


if __name__ == "__main__":
    unittest.main()
