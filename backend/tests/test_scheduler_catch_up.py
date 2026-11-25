"""A cron job missed while the backend was down runs at startup
(scheduler.cron_run_missed / CATCH_UP_LAST_RUN_SQL)."""

from datetime import datetime, timezone

from apscheduler.triggers.cron import CronTrigger

from app import scheduler

UTC = timezone.utc
NIGHTLY = CronTrigger.from_crontab("0 2 * * *", timezone=UTC)


def test_never_run_counts_as_missed():
    assert scheduler.cron_run_missed(NIGHTLY, None, datetime(2026, 11, 25, 17, 0, tzinfo=UTC))


def test_ran_last_night_is_not_missed():
    last = datetime(2026, 11, 25, 2, 0, 5, tzinfo=UTC)
    assert not scheduler.cron_run_missed(NIGHTLY, last, datetime(2026, 11, 25, 17, 0, tzinfo=UTC))


def test_down_over_night_is_missed():
    last = datetime(2026, 11, 24, 2, 0, 5, tzinfo=UTC)
    assert scheduler.cron_run_missed(NIGHTLY, last, datetime(2026, 11, 25, 9, 0, tzinfo=UTC))


def test_weeks_old_run_is_missed():
    last = datetime(2026, 11, 13, 2, 0, 5, tzinfo=UTC)
    assert scheduler.cron_run_missed(NIGHTLY, last, datetime(2026, 11, 25, 17, 0, tzinfo=UTC))


def test_deep_scan_is_caught_up_and_reads_a_full_scan():
    assert "index advisor" in scheduler.CATCH_UP_LAST_RUN_SQL["deep_scan"]
    assert set(scheduler.CATCH_UP_LAST_RUN_SQL) <= set(scheduler.KNOWN_JOB_NAMES)
