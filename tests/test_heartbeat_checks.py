"""Tests for util/heartbeat_checks.py's two date windows.

Both decide what a heartbeat run is told to look at: a wrong boundary
means an election held yesterday, or an event starting next week, quietly
drops out of the report, with nothing failing.
"""

import datetime as dt
import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "util"))

import heartbeat_checks as hc  # noqa: E402

TODAY = dt.date(2026, 12, 1)


class UpcomingWindowTests(unittest.TestCase):

    def test_window_boundaries(self):
        events = [
            {"date": "2026-11-30", "title": "ended yesterday"},
            {"date": "2026-12-01", "title": "today"},
            {"date": "2027-01-15", "title": "day 45"},
            {"date": "2027-01-16", "title": "day 46"},
            {"date": "2026-11-28", "end_date": "2026-12-03", "title": "running"},
        ]
        titles = [e["title"] for e in hc.upcoming_window(events, today=TODAY)]
        self.assertEqual(titles, ["running", "today", "day 45"])

    def test_malformed_dates_are_skipped(self):
        self.assertEqual(hc.upcoming_window([{"date": "soon"}, {"title": "x"}], today=TODAY), [])


class HeldElectionsTests(unittest.TestCase):

    def _run(self, then, now):
        def fake_load(spec):
            return now if spec.startswith("HEAD:") else then
        with mock.patch.object(hc, "_elections_at", side_effect=fake_load), \
                mock.patch.object(hc.subprocess, "check_output", return_value="abc123\n"):
            return [e["title"] for e in hc.held_elections(today=TODAY)]

    def test_removed_and_inside_window_is_listed(self):
        then = [
            {"date": "2026-11-28", "title": "Victorian state election"},  # removed, held
            {"date": "2026-10-20", "title": "Too old"},                   # removed, before window
            {"date": "2027-03-13", "title": "NSW state election"},        # still listed
        ]
        now = [{"date": "2027-03-13", "title": "NSW state election"}]
        self.assertEqual(self._run(then, now), ["Victorian state election"])

    def test_yaml_dates_compare_with_string_dates(self):
        # yaml.safe_load turns an unquoted date into a datetime.date; the
        # same entry must still count as "still listed".
        then = [{"date": dt.date(2026, 11, 28), "title": "X"}]
        now = [{"date": dt.date(2026, 11, 28), "title": "X"}]
        self.assertEqual(self._run(then, now), [])

    def test_no_history_old_enough(self):
        with mock.patch.object(hc.subprocess, "check_output", return_value="\n"):
            self.assertEqual(hc.held_elections(today=TODAY), [])


if __name__ == "__main__":
    unittest.main()
