"""The clock that dispatches nightly.yml must fire at the right instants, once each.

From late November GitHub started every scheduled run six to twenty-four hours
late, so nights were refused as too late to decide. ballast/clock.py moves the
timing out of cron and into a dispatch chain. These tests hold it to the calendar
(sessions.py, so daylight saving and early closes follow), to the hand-over (a
chain of jobs must fire every instant exactly once), and to the workflows it
drives (a dispatch whose task nightly.yml does not wire would run nothing).
"""
from __future__ import annotations

import datetime as dt
import unittest
from pathlib import Path
from unittest import mock

import yaml

from ballast import clock
from ballast.holidays import is_trading_day
from ballast.schedule import MAX_WINDOW_ELAPSED
from ballast.sessions import UTC, close_utc, current_session, open_utc, overnight_window

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def at(stamp: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stamp).replace(tzinfo=UTC)


def nights(since: str, until: str) -> list[dt.datetime]:
    return [t for t, task in clock.due_between(at(since), at(until)) if task == "night"]


class TheClockFollowsTheCalendar(unittest.TestCase):
    def test_the_first_decide_follows_the_close_through_daylight_saving(self):
        summer = nights("2026-10-15 00:00", "2026-10-15 23:59")
        winter = nights("2026-12-10 00:00", "2026-12-10 23:59")
        self.assertEqual(summer[0], at("2026-10-15 20:05"))     # EDT close 20:00Z
        self.assertEqual(winter[0], at("2026-12-10 21:05"))     # EST close 21:00Z

    def test_an_early_close_moves_the_decide_with_it(self):
        # 2026-11-27, the half day after Thanksgiving, closed at 18:00Z.
        self.assertEqual(nights("2026-11-27 00:00", "2026-11-27 23:59")[0],
                         at("2026-11-27 18:05"))

    def test_weekends_and_holidays_dispatch_nothing(self):
        self.assertEqual(clock.due_between(at("2026-12-12 00:00"), at("2026-12-13 23:59")),
                         [])                                     # Saturday, Sunday
        self.assertEqual(clock.due_between(at("2026-11-26 00:00"), at("2026-11-26 23:59")),
                         [])                                     # Thanksgiving

    def test_every_decide_resolves_to_its_own_session_and_is_in_time(self):
        for when in nights("2026-03-01 00:00", "2027-03-01 00:00"):
            session = current_session(when)
            self.assertEqual(session, when.date(), f"{when} decides the wrong night")
            start, end = overnight_window(session)
            elapsed = (when - start) / (end - start)
            self.assertLess(elapsed, MAX_WINDOW_ELAPSED, f"{when} would be refused")
            self.assertGreater(when, close_utc(session))

    def test_every_settle_lands_after_the_open_it_settles(self):
        for when, task in clock.due_between(at("2026-03-01 00:00"), at("2027-03-01 00:00")):
            if task == "morning":
                self.assertTrue(is_trading_day(when.date()), f"{when} settles a closed day")
                self.assertGreater(when, open_utc(when.date()), f"{when} is before the open")


class TheHandOverLosesAndRepeatsNothing(unittest.TestCase):
    def test_consecutive_jobs_fire_each_instant_exactly_once(self):
        start, end = at("2026-12-01 00:00"), at("2026-12-22 00:00")
        whole = clock.due_between(start, end)
        chained: list[tuple[dt.datetime, str]] = []
        edge = start
        while edge < end:
            nxt = min(edge + dt.timedelta(minutes=clock.BUDGET_MINUTES), end)
            chained += clock.due_between(edge, nxt)
            edge = nxt
        self.assertEqual(chained, whole)
        self.assertTrue(whole)

    def test_an_instant_on_the_boundary_belongs_to_the_earlier_job(self):
        t = at("2026-12-10 21:05")
        self.assertIn((t, "night"), clock.due_between(t - dt.timedelta(hours=1), t))
        self.assertNotIn((t, "night"), clock.due_between(t, t + dt.timedelta(hours=1)))

    def test_run_fires_in_order_and_fires_a_late_instant_at_once(self):
        fired: list[str] = []
        now = at("2026-12-10 21:30")                 # 21:05 already past, 22:00 ahead
        with mock.patch.object(clock.time, "sleep") as sleep, \
             mock.patch.object(clock, "_now", return_value=now):
            stopped = clock.run(at("2026-12-10 21:00"), at("2026-12-10 23:00"), fired.append)
        self.assertEqual(fired, ["night", "night"])
        self.assertEqual(stopped, at("2026-12-10 23:00"))
        self.assertEqual(sleep.call_args_list[0].args[0], 30 * 60)   # until 22:00

    def test_a_fresh_start_does_not_replay_old_nights(self):
        self.assertLessEqual(clock.RESTART_LOOKBACK, dt.timedelta(minutes=30))


class TheWorkflowsAgree(unittest.TestCase):
    def _load(self, name: str) -> dict:
        return yaml.safe_load((WORKFLOWS / name).read_text())

    def test_nightly_accepts_every_task_the_clock_dispatches(self):
        nightly = self._load("nightly.yml")
        options = nightly[True]["workflow_dispatch"]["inputs"]["task"]["options"]
        steps = {s.get("name", ""): s.get("if", "") for s in nightly["jobs"]["run"]["steps"]}
        decide = next(v for k, v in steps.items() if k.startswith("Decide"))
        settle = next(v for k, v in steps.items() if k.startswith("Settle"))
        self.assertIn("night", options)
        self.assertIn("morning", options)
        self.assertIn("inputs.task == 'night'", decide)
        self.assertIn("inputs.task == 'morning'", settle)

    def test_the_clock_can_dispatch_and_keeps_one_job_at_a_time(self):
        wf = self._load("clock.yml")
        self.assertEqual(wf["permissions"].get("actions"), "write")
        self.assertEqual(wf["concurrency"]["group"], "ballast-clock")
        self.assertFalse(wf["concurrency"]["cancel-in-progress"])
        self.assertIn("schedule", wf[True])                     # the restarter
        self.assertIn("since", wf[True]["workflow_dispatch"]["inputs"])

    def test_the_job_outlives_its_budget_and_always_hands_over(self):
        job = self._load("clock.yml")["jobs"]["keep-time"]
        self.assertGreater(job["timeout-minutes"], clock.BUDGET_MINUTES + 10)
        self.assertLessEqual(job["timeout-minutes"], 360)
        hand_over = job["steps"][-1]
        self.assertIn("gh workflow run clock.yml", hand_over["run"])
        self.assertIn("!cancelled()", hand_over["if"])
        self.assertNotIn("success()", hand_over["if"])


if __name__ == "__main__":
    unittest.main()
