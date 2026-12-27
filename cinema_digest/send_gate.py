"""Decide whether a timed GitHub run should send the weekly digest, and wait for 6pm if it is early.

GitHub starts timed runs anything from minutes to most of a day late, so the workflow asks for many of them and this
gate keeps one: the first to start on Tuesday afternoon waits for 6pm UK time and sends. A run that starts after 6pm
sends only if none has. Every other run stops here.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UK = ZoneInfo("Europe/London")
TUESDAY = 1
SEND_HOUR = 18
# A GitHub job may run for 6 hours at most
MAX_WAIT = timedelta(hours=5, minutes=30)
# How long after 6pm a missed digest is still worth sending
LATEST = timedelta(hours=18)
SEND_JOB = "send-digest"
SEND_STEP = "Run cinema digest"


def due_time(now: datetime) -> datetime:
    """The 6pm Tuesday this run belongs to: the next one, or the last one while it can still be sent late."""
    local = now.astimezone(UK)
    day = local.date() + timedelta(days=(TUESDAY - local.weekday()) % 7)
    due = datetime(day.year, day.month, day.day, SEND_HOUR, tzinfo=UK)
    last = datetime.combine(day - timedelta(days=7), due.time(), tzinfo=UK)
    late = now.astimezone(timezone.utc) - last.astimezone(timezone.utc)
    return last if late <= LATEST else due


def _utc(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _until(due: datetime, now: datetime) -> timedelta:
    return due.astimezone(timezone.utc) - now.astimezone(timezone.utc)


def _started(runs: list[dict], run_id: int, now: datetime) -> datetime:
    return next((_utc(r["run_started_at"]) for r in runs if r["id"] == run_id), now)


def another_run_has_it(runs: list[dict], run_id: int, due: datetime, now: datetime) -> bool:
    """A timed run that started before this one, inside the waiting window, and is still going will send this digest.

    Compared by start time, not number: GitHub can start an older run after a newer one.
    """
    mine = _started(runs, run_id, now)
    return any(
        r["id"] != run_id
        and r["event"] == "schedule"
        and r["status"] != "completed"
        and (_utc(r["run_started_at"]), r["id"]) < (mine, run_id)
        and _until(due, _utc(r["run_started_at"])) <= MAX_WAIT
        for r in runs
    )


def already_sent(runs: list[dict], run_id: int, due: datetime, jobs_of) -> bool:
    """Whether a real run finished the step that sends the email since Tuesday morning.

    Judged by when that step finished, because a run made on Monday night can wait and send on Tuesday.
    """
    since = due - timedelta(hours=12)
    for run in runs:
        if run["id"] == run_id or "dry run" in run["display_title"] or _utc(run["created_at"]) < since - timedelta(days=2):
            continue
        for job in jobs_of(run["id"]):
            for step in job.get("steps") or []:
                if (job["name"], step["name"], step["conclusion"]) == (SEND_JOB, SEND_STEP, "success") and _utc(
                    step["completed_at"]
                ) >= since:
                    return True
    return False


def decide(now: datetime, run_id: int, list_runs, jobs_of, sleep=time.sleep) -> tuple[bool, str]:
    due = due_time(now)
    wait = _until(due, now)
    too_early = False, f"Too early: the digest is due {due:%a %d %b %H:%M}"
    if wait > MAX_WAIT:
        return too_early
    runs = list_runs()
    # Judged by the start time GitHub records, as other runs judge this one by it
    if _until(due, _started(runs, run_id, now)) > MAX_WAIT:
        return too_early
    if another_run_has_it(runs, run_id, due, now):
        return False, "An earlier run is already waiting to send"
    if wait > timedelta(0):
        print(f"Waiting until {due:%H:%M} UK time", flush=True)
        sleep(wait.total_seconds())
        try:
            sent = already_sent(list_runs(), run_id, due, jobs_of)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            # A second email beats none
            return True, f"Sending: GitHub could not say whether it has gone out ({error})"
    else:
        sent = already_sent(list_runs(), run_id, due, jobs_of)
    return (False, "Already sent") if sent else (True, "Sending")


def _gh(path: str) -> dict:
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout)


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    if os.environ["GITHUB_EVENT_NAME"] == "schedule":
        send, why = decide(
            datetime.now(timezone.utc),
            int(os.environ["GITHUB_RUN_ID"]),
            lambda: _gh(f"repos/{repo}/actions/workflows/cinema_digest.yml/runs?per_page=60")["workflow_runs"],
            lambda run: _gh(f"repos/{repo}/actions/runs/{run}/jobs")["jobs"],
        )
    else:
        send, why = True, "Started by hand"
    print(why)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"send={'true' if send else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
