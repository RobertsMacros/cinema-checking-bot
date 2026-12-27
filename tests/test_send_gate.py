"""The gate that lets one timed GitHub run send the digest at 6pm on Tuesday."""

from datetime import datetime, timedelta, timezone

import pytest

from cinema_digest.send_gate import MAX_WAIT, UK, decide, due_time

ME = 500


def uk(*parts):
    return datetime(*parts, tzinfo=UK)


def stamp(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(id_, started, event="schedule", status="completed", title="Cinema Digest", created=None):
    return {"id": id_, "event": event, "status": status, "display_title": title,
            "created_at": stamp(created or started), "run_started_at": stamp(started)}


def jobs(sent_at):
    step = {"name": "Run cinema digest", "conclusion": "success" if sent_at else "skipped", "completed_at": sent_at and stamp(sent_at)}
    return [{"name": "gate", "steps": []}, {"name": "send-digest", "steps": [step]}]


def ask(now, runs=(), sent=None, late_runs=None):
    """sent maps a run's id to when its email went out."""
    slept = []
    lists = iter([list(runs), list(runs if late_runs is None else late_runs)])
    send, why = decide(now, ME, lambda: next(lists), lambda i: jobs((sent or {}).get(i)), slept.append)
    return send, why, slept


@pytest.mark.parametrize("day", [(2026, 12, 29), (2026, 7, 7)])  # GMT and BST
def test_an_early_tuesday_run_waits_for_6pm_uk_time_then_sends(day):
    send, _, slept = ask(uk(*day, 13, 30))
    assert send and slept == [4.5 * 3600]


@pytest.mark.parametrize("now", [uk(2026, 12, 28, 23, 0), uk(2026, 12, 29, 9, 0), uk(2026, 12, 30, 12, 1), uk(2027, 1, 1, 18, 0)])
def test_a_run_outside_the_window_stops_without_waiting(now):
    send, _, slept = ask(now)
    assert not send and not slept


def test_only_the_first_run_in_the_window_waits():
    now = uk(2026, 12, 29, 15, 0)
    waiting = run(400, uk(2026, 12, 29, 13, 0), status="in_progress")
    assert ask(now, [waiting])[0] is False
    # A run that started too early is about to stop, and a later one gives way to this one
    assert ask(now, [run(400, uk(2026, 12, 29, 9, 0), status="in_progress")])[0] is True
    assert ask(now, [run(600, now, status="in_progress")])[0] is True


def test_a_late_run_sends_only_when_none_has():
    now = uk(2026, 12, 29, 20, 0)
    earlier = run(400, uk(2026, 12, 29, 13, 0))
    assert ask(now, [earlier], sent={400: uk(2026, 12, 29, 18, 2)})[0] is False
    assert ask(now, [earlier])[0] is True
    assert ask(uk(2026, 12, 30, 5, 58), [earlier], sent={400: uk(2026, 12, 29, 18, 2)})[0] is False
    assert ask(uk(2026, 12, 30, 5, 58), [earlier])[0] is True


def test_the_run_that_started_first_wins_when_an_older_run_starts_late():
    now = uk(2026, 12, 29, 14, 0)
    newer_but_waiting = run(600, uk(2026, 12, 29, 13, 0), status="in_progress")
    assert ask(now, [newer_but_waiting, run(ME, now, status="in_progress")])[0] is False
    older_but_after = run(400, uk(2026, 12, 29, 15, 0), status="in_progress")
    assert ask(now, [older_but_after, run(ME, now, status="in_progress")])[0] is True


def test_a_run_that_started_just_before_the_window_does_not_claim_the_digest():
    # Later runs judge it by its start time and would not see it waiting
    mine = run(ME, uk(2026, 12, 29, 12, 29), status="in_progress")
    send, _, slept = ask(uk(2026, 12, 29, 12, 31), [mine])
    assert not send and not slept


def test_a_run_made_on_monday_that_sent_on_tuesday_counts_as_sent():
    monday = run(400, uk(2026, 12, 29, 13, 0), created=uk(2026, 12, 28, 18, 17))
    assert ask(uk(2026, 12, 29, 20, 0), [monday], sent={400: uk(2026, 12, 29, 18, 2)})[0] is False


def test_a_digest_sent_by_hand_while_waiting_is_not_sent_twice():
    by_hand = run(450, uk(2026, 12, 29, 16, 0), event="workflow_dispatch")
    assert ask(uk(2026, 12, 29, 14, 0), [], sent={450: uk(2026, 12, 29, 16, 2)}, late_runs=[by_hand])[0] is False


def test_dry_runs_and_last_weeks_digest_do_not_count_as_sent():
    dry = run(450, uk(2026, 12, 29, 16, 0), event="workflow_dispatch", title="Cinema Digest (dry run)")
    last_week = run(300, uk(2026, 12, 22, 18, 0))
    assert ask(uk(2026, 12, 29, 20, 0), [dry, last_week], sent={450: uk(2026, 12, 29, 16, 2), 300: uk(2026, 12, 22, 18, 2)})[0] is True


def test_the_waiting_run_still_sends_if_github_cannot_be_asked():
    calls = []

    def list_runs():
        calls.append(1)
        if len(calls) > 1:
            raise OSError("no answer")
        return []

    assert decide(uk(2026, 12, 29, 14, 0), ME, list_runs, lambda i: [], lambda s: None)[0] is True


def test_the_wait_fits_in_a_github_job():
    assert MAX_WAIT < timedelta(hours=5, minutes=45)
    assert due_time(uk(2026, 12, 29, 18, 0)) == uk(2026, 12, 29, 18, 0)
