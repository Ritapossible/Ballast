"""Start the nightly run on time, because GitHub's scheduler no longer does.

From late November the scheduled runs stopped being an hour or two late and began
landing six to twenty-four hours late, every cron alike. Measured from the
Actions API by the 21:00Z/21:05Z pair, which is the only two crons five minutes
apart and so can be told apart from the rest: 6.0h to 6.9h late on 2026-11-24..28,
then 12.7h, 19.6h, 23.8h, 13.5h, 5.7h, 10.0h, 8.3h and 12.2h on the nights of
2026-11-30..12-09. A decide that lands past half the window is refused, so most of
those nights were lost however many backup crons were scheduled: adding crons adds
more runs to the same late queue.

A `workflow_dispatch` run is created by the API call that asks for it, not by the
scheduler, so it is not queued behind the late crons. So the timing moves out of
cron and into this clock:

- clock.yml runs one job at a time (concurrency group `ballast-clock`). Each job
  sleeps until the next due instant below, dispatches nightly.yml with the matching
  task, and keeps going until its time budget is spent.
- Before it exits it dispatches clock.yml again, handing over the instant it
  stopped at, so the next job picks up exactly where this one left off. GitHub
  lets the workflow's own GITHUB_TOKEN create a `workflow_dispatch` run, which it
  allows for no other event.
- clock.yml also keeps a cron. Late or not, a cron that lands while a job is
  alive just waits behind it and is replaced by that job's successor; one that
  lands when the chain has broken restarts it. The nightly crons stay too, as the
  backups they always were: deciding twice is a no-op.

The due instants are derived from sessions.py, so they follow the close through
daylight saving and early-close days instead of being pinned to UTC like a cron.

Stdlib only, like the rest of the package.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request

from .holidays import is_trading_day
from .sessions import UTC, close_utc, open_utc

#: Minutes after the close and after the open at which each half is dispatched,
#: with one backup each. They mirror the crons nightly.yml already carries: five
#: past the close (the earliest minute current_session() resolves to the right
#: night), an hour after it, an hour after the open and the 13:00 ET backup settle.
DECIDE_AFTER_CLOSE = (5, 60)
SETTLE_AFTER_OPEN = (60, 210)

#: How long one clock job sleeps before handing over. GitHub kills a job at six
#: hours; this leaves half an hour for checkout, a late dispatch and the handover.
BUDGET_MINUTES = 330

#: How far back a job with no hand-over (one a cron or a person started) looks
#: for an instant it should already have dispatched. Covers the minute or two a
#: broken hand-over can lose without re-firing a whole night; anything older is
#: the nightly crons' to catch.
RESTART_LOOKBACK = dt.timedelta(minutes=15)


def due_between(since: dt.datetime, until: dt.datetime) -> list[tuple[dt.datetime, str]]:
    """Every (instant, task) with since < instant <= until, in time order.

    `task` is the nightly.yml dispatch input: "night" to decide, "morning" to settle.
    Only trading days produce instants, so a weekend or a holiday is slept through.
    """
    out: list[tuple[dt.datetime, str]] = []
    day = (since - dt.timedelta(days=1)).date()
    while day <= until.date():
        if is_trading_day(day):
            close, open_ = close_utc(day), open_utc(day)
            out += [(close + dt.timedelta(minutes=m), "night") for m in DECIDE_AFTER_CLOSE]
            out += [(open_ + dt.timedelta(minutes=m), "morning") for m in SETTLE_AFTER_OPEN]
        day += dt.timedelta(days=1)
    return sorted((t, task) for t, task in out if since < t <= until)


def dispatch(repo: str, token: str, workflow: str, ref: str,
             inputs: dict[str, str], attempts: int = 5) -> None:
    """POST a workflow_dispatch, retrying a transient refusal.

    Raises after the last attempt: a dispatch that never happened must fail the
    job where it can be seen, not be logged and forgotten.
    """
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    body = json.dumps({"ref": ref, "inputs": inputs}).encode()
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                print(f"dispatched {workflow} {inputs} on {ref}: HTTP {resp.status}",
                      flush=True)
                return
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"dispatch {workflow} {inputs} attempt {attempt} failed: {exc}",
                  flush=True)
            if attempt == attempts:
                raise
            time.sleep(min(60, 5 * 2 ** attempt))


def _parse(stamp: str) -> dt.datetime:
    when = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _now() -> dt.datetime:
    return dt.datetime.now(UTC)


def run(since: dt.datetime, until: dt.datetime, fire) -> dt.datetime:
    """Sleep through (since, until], calling fire(task) at each due instant.

    Returns `until`, the instant the next job must start from. A due instant that
    is already past when it is reached (a slow start) fires at once rather than
    being skipped: nightly.run() decides for itself whether it is still in time.
    """
    for when, task in due_between(since, until):
        wait = (when - _now()).total_seconds()
        print(f"next: {task} at {when:%Y-%m-%d %H:%MZ} (in {max(wait, 0) / 60:.0f} min)",
              flush=True)
        if wait > 0:
            time.sleep(wait)
        fire(task)
    wait = (until - _now()).total_seconds()
    if wait > 0:
        time.sleep(wait)
    return until


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", default="",
                    help="ISO instant the previous clock job stopped at; empty for a "
                         "fresh start, which looks back a few minutes only")
    ap.add_argument("--budget", type=int, default=BUDGET_MINUTES,
                    help="minutes this job keeps time before handing over")
    ap.add_argument("--plan", action="store_true",
                    help="print what would be dispatched and exit; sleeps and sends nothing")
    args = ap.parse_args(argv)

    now = _now()
    since = _parse(args.since) if args.since else now - RESTART_LOOKBACK
    # A hand-over far in the past means the chain was down; do not replay it.
    since = max(since, now - dt.timedelta(minutes=args.budget))
    until = now + dt.timedelta(minutes=args.budget)

    if args.plan:
        for when, task in due_between(since, until):
            print(f"{when:%Y-%m-%d %H:%MZ}  {task}")
        print(f"hand over at {until:%Y-%m-%d %H:%MZ}")
        return 0

    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GITHUB_TOKEN"]
    ref = os.environ.get("BALLAST_REF", "main")
    stopped = run(since, until,
                  lambda task: dispatch(repo, token, "nightly.yml", ref, {"task": task}))
    stamp = stopped.strftime("%Y-%m-%dT%H:%M:%SZ")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"until={stamp}\n")
    print(f"hand over at {stamp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
