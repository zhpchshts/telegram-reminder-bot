import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import DeleteMessage, SendMessage
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app import database as database_module
from app import completion_service as completion_service_module
from app import reminder_service as reminder_service_module
from app import scheduler as scheduler_module
from app.calendar_trigger import is_current_hourly_occurrence, is_within_hourly_window
from app.constants import REMINDER_KIND_TEXT, REMINDER_KIND_WEATHER
from app.scheduler import (
    build_reminder_message,
    format_next_run_line,
    schedule_healthcheck,
    schedule_reminder,
    send_healthcheck,
)
from app.reminder_models import ReminderCreateData, ReminderReadData
from app.schedule_calculations import get_equivalent_occurrence_times


class FakeScheduler:
    def __init__(self) -> None:
        self.jobs = []

    def add_job(self, func, **kwargs) -> None:
        self.jobs.append(
            {
                "func": func,
                **kwargs,
            }
        )

    def get_job(self, job_id: str):
        return None


class FakeJob:
    def __init__(self, next_run_time: datetime | None) -> None:
        self.next_run_time = next_run_time


class FakeSchedulerWithJob:
    def __init__(self, job) -> None:
        self.job = job

    def get_job(self, job_id: str):
        return self.job


class FakeBot:
    def __init__(self) -> None:
        self.messages = []
        self.deleted_messages = []
        self.sent_at = datetime(2026, 7, 7, 4, 30, tzinfo=timezone.utc)
        self.next_message_id = 1

    async def send_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str | None = None,
        reply_markup=None,
        entities=None,
    ):
        self.messages.append(
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": parse_mode,
                **({"entities": entities} if entities is not None else {}),
            }
        )
        message = SimpleNamespace(
            message_id=self.next_message_id,
            date=self.sent_at,
        )
        self.next_message_id += 1
        return message

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        self.deleted_messages.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
            }
        )
        return True


def use_scheduler_test_db(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(database_module, "DB_PATH", tmp_path / "scheduler.db")
    database_module.init_db()


def build_reminder_data(
    *,
    reminder_id: int = 1,
    chat_id: int = 100,
    reminder_text: str = "Тест",
    reminder_kind: str = REMINDER_KIND_TEXT,
    schedule_type: str = "every_days",
    start_at: datetime | None = None,
    timezone_name: str = "UTC",
    tracking_started_at: datetime | None = None,
    last_handled_at: datetime | None = None,
    delete_after_two_days: bool = False,
    interval_days: int | None = 1,
    interval_weeks: int | None = None,
    day_of_week: str | None = None,
    month_week_number: int | None = None,
    month_day: int | None = None,
    revision: int = 1,
) -> ReminderReadData:
    actual_start_at = start_at or datetime(2026, 7, 1, 10, 0)
    actual_tracking_started_at = tracking_started_at or datetime(
        2026, 7, 1, 0, 0, tzinfo=timezone.utc
    )
    return ReminderReadData(
        id=reminder_id,
        chat_id=chat_id,
        reminder_text=reminder_text,
        reminder_kind=reminder_kind,
        schedule_type=schedule_type,
        start_at=actual_start_at,
        timezone_name=timezone_name,
        delivery_tracking_started_at_utc=actual_tracking_started_at,
        last_handled_scheduled_for_utc=last_handled_at,
        delete_after_two_days=delete_after_two_days,
        interval_days=interval_days,
        interval_weeks=interval_weeks,
        day_of_week=day_of_week,
        month_week_number=month_week_number,
        month_day=month_day,
        revision=revision,
    )


@pytest.fixture
def scheduler_clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    return Clock


@pytest.fixture
def expired_location_cache_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(
        scheduler_module,
        "delete_expired_weather_location_cache",
        lambda **kwargs: calls.append(kwargs) or 0,
    )
    return calls


def test_schedule_once_reminder_adds_date_job(monkeypatch) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    start_at = datetime(2026, 6, 8, 12, 12)

    schedule_reminder(
        bot=FakeBot(),
        reminder_id=1,
        schedule_type="once",
        start_at=start_at,
    )

    assert len(fake_scheduler.jobs) == 1

    job = fake_scheduler.jobs[0]

    expected = start_at.replace(tzinfo=ZoneInfo("Asia/Yekaterinburg"))
    assert job["trigger"].get_next_fire_time(None, expected) == expected
    assert job["trigger"].get_next_fire_time(expected, expected) is None
    assert job["id"] == "1"
    assert job["replace_existing"] is True
    assert job["func"] == scheduler_module.run_scheduled_reminder
    assert job["args"][1:] == [1]
    assert job["max_instances"] == 1
    assert job["coalesce"] is True
    assert job["misfire_grace_time"] == int(
        scheduler_module.WEATHER_CATCHUP_MAX_AGE.total_seconds()
    )
    assert job["name"] == "reminder-revision:1"


def test_removed_chat_resumes_at_next_calendar_occurrence_after_restart(
    monkeypatch, tmp_path, scheduler_clock
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(database_module, "datetime", scheduler_clock)
    bot = FakeBot()
    chat_id = -101
    first = scheduler_clock.current + timedelta(hours=1)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=chat_id,
        reminder_text="Раз в два дня",
        schedule_type="every_days",
        interval_days=2,
        start_at=first,
        timezone="UTC",
    )

    async def scenario() -> None:
        original = AsyncIOScheduler(timezone=timezone.utc)
        monkeypatch.setattr(scheduler_module, "scheduler", original)
        original.start(paused=True)
        try:
            await scheduler_module.restore_active_reminders(bot)
            assert original.get_job(str(reminder_id)).next_run_time == first
            before_leave = scheduler_module.build_reminder_read_data(
                database_module.get_active_reminder_from_db(reminder_id)
            )
            await scheduler_module.update_chat_reminder_membership(
                bot,
                chat_id,
                is_member=False,
                event_at=scheduler_clock.current,
                update_id=1,
            )
            assert original.get_job(str(reminder_id)) is None
            scheduler_module.schedule_reminder_data(bot, before_leave)
            assert original.get_job(str(reminder_id)) is None
        finally:
            original.shutdown()

        scheduler_clock.current = first + timedelta(days=4)
        restored = AsyncIOScheduler(timezone=timezone.utc)
        monkeypatch.setattr(scheduler_module, "scheduler", restored)
        restored.start(paused=True)
        try:
            await scheduler_module.restore_active_reminders(bot)
            await scheduler_module.run_scheduled_reminder(bot, reminder_id)
            await scheduler_module.process_due_reminder_deliveries(bot)
            assert restored.get_job(str(reminder_id)) is None
            assert bot.messages == []

            # Process a delayed join exactly when another occurrence would be due.
            await scheduler_module.update_chat_reminder_membership(
                bot,
                chat_id,
                is_member=True,
                event_at=first + timedelta(days=3),
                update_id=2,
            )
            await scheduler_module.process_due_reminder_deliveries(bot)
            await scheduler_module.restore_active_reminders(bot)
            next_run = first + timedelta(days=6)
            assert restored.get_job(str(reminder_id)).next_run_time == next_run
            assert bot.messages == []

            scheduler_clock.current = next_run
            await scheduler_module.run_scheduled_reminder(bot, reminder_id)
            await scheduler_module.process_due_reminder_deliveries(bot)
            assert [message["text"] for message in bot.messages] == ["🔔 Раз в два дня"]
        finally:
            restored.shutdown()

    asyncio.run(scenario())


def test_schedule_reminder_does_not_replace_higher_revision_job(monkeypatch) -> None:
    class SchedulerWithNewerJob(FakeScheduler):
        def get_job(self, job_id: str):
            return SimpleNamespace(name="reminder-revision:3")

    fake_scheduler = SchedulerWithNewerJob()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    schedule_reminder(
        bot=FakeBot(),
        reminder_id=1,
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
        reminder_revision=2,
    )

    assert fake_scheduler.jobs == []


def test_prepare_future_jobs_skips_catchup_and_continues_after_invalid_row(
    monkeypatch, tmp_path, scheduler_clock, caplog
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(database_module, "datetime", scheduler_clock)
    first = scheduler_clock.current + timedelta(hours=1)
    once = database_module.create_reminder_in_db(
        chat_id=-102,
        reminder_text="Один раз",
        start_at=first,
        schedule_type="once",
        timezone="UTC",
    )
    daily = database_module.create_reminder_in_db(
        chat_id=-102,
        reminder_text="Ежедневно",
        start_at=first,
        schedule_type="every_days",
        interval_days=1,
        timezone="UTC",
    )
    rows = database_module.get_all_active_reminders()
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_reminders",
        lambda: [{"id": -1, "chat_id": -102}, *rows],
    )
    scheduler_clock.current = first + timedelta(days=3)
    jobs = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", jobs)
    bot = FakeBot()
    asyncio.run(scheduler_module.prepare_future_reminder_jobs(bot))

    assert bot.messages == []
    assert database_module.get_active_reminder_from_db(once) is not None
    [job] = jobs.jobs
    assert job["id"] == str(daily)
    assert job["next_run_time"] == first + timedelta(days=4)
    assert "stage=future_job_reconciliation" in caplog.text


def test_schedule_every_days_reminder_registers_selected_calendar_interval(monkeypatch):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    start_at = datetime(2026, 6, 8, 12, 12)

    schedule_reminder(
        bot=FakeBot(),
        reminder_id=2,
        schedule_type="every_days",
        start_at=start_at,
        interval_days=3,
    )

    job = fake_scheduler.jobs[0]

    expected = start_at.replace(tzinfo=ZoneInfo("Asia/Yekaterinburg"))
    assert job["trigger"].get_next_fire_time(None, expected) == expected
    assert job["trigger"].get_next_fire_time(
        expected, expected
    ) == expected + timedelta(days=3)
    assert job["id"] == "2"


@pytest.mark.parametrize(
    ("start", "hours", "first", "following"),
    [
        ("2026-07-01T21:15", 5, "21:15+02:00", "2026-07-02T02:15+02:00"),
        ("2026-03-29T01:30", 1, "01:30+01:00", "2026-03-29T03:30+02:00"),
        ("2026-03-29T02:30", 1, "03:00+02:00", "2026-03-29T04:00+02:00"),
        ("2026-10-25T02:30", 1, "02:30+02:00", "2026-10-25T02:30+01:00"),
    ],
)
def test_hourly_interval_keeps_elapsed_hours_over_midnight_and_dst(
    start, hours, first, following
) -> None:
    selected = datetime.fromisoformat(start)
    fields = {
        "schedule_type": "every_hours",
        "start_at": selected,
        "timezone_name": "Europe/Berlin",
        "interval_hours": hours,
    }
    trigger = scheduler_module.build_reminder_trigger(**fields)
    initial = trigger.get_next_fire_time(
        None, selected.replace(tzinfo=timezone.utc) - timedelta(days=1)
    )
    assert initial.isoformat(timespec="minutes") == f"{selected.date()}T{first}"
    second = trigger.get_next_fire_time(initial, initial + timedelta(days=1))
    assert second.isoformat(timespec="minutes") == following
    assert second.astimezone(timezone.utc) - initial.astimezone(timezone.utc) == (
        timedelta(hours=hours)
    )
    preview = scheduler_module.get_next_run_at_for_schedule(
        **fields, now=initial.astimezone(timezone.utc) + timedelta(microseconds=1)
    )
    assert preview.isoformat(timespec="minutes") == following


def test_hourly_interval_preserves_explicit_second_fold_after_reload() -> None:
    zone = ZoneInfo("Europe/Berlin")
    selected = datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=zone)
    before = datetime.fromisoformat("2026-10-24T22:00:00Z")
    first = datetime.fromisoformat("2026-10-25T01:30:00Z")
    # A live request carries ZoneInfo. SQLite retains only the numeric offset.
    for anchor in (selected, datetime.fromisoformat(selected.isoformat())):
        fields = dict(
            schedule_type="every_hours",
            start_at=anchor,
            timezone_name=zone.key,
            interval_hours=5,
        )
        initial = scheduler_module.get_next_run_at_for_schedule(**fields, now=before)
        assert initial.astimezone(timezone.utc) == first
        following = scheduler_module.get_next_run_at_for_schedule(
            **fields, now=first + timedelta(seconds=1)
        )
        assert following.astimezone(timezone.utc) == first + timedelta(hours=5)


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (
            "06:00",
            "22:00",
            ["01 08:30", "01 12:30", "01 16:30", "01 20:30", "02 08:30"],
        ),
        ("11:00", "20:30", ["01 12:30", "01 16:30", "01 20:30", "02 08:30"]),
        ("16:30", "20:29", ["01 16:30", "02 08:30"]),
        ("22:01", "22:00", ["02 08:30", "02 12:30"]),
    ],
)
def test_hourly_window_uses_local_slots_and_restarts_each_day(
    start, end, expected
) -> None:
    trigger = scheduler_module.build_reminder_trigger(
        schedule_type="every_hours",
        start_at=datetime.fromisoformat(f"2026-07-01T{start}"),
        timezone_name="Asia/Yekaterinburg",
        interval_hours=4,
        window_start="08:30",
        window_end=end,
    )
    now = datetime(2026, 7, 1, tzinfo=timezone.utc)
    previous = None
    for slot in expected:
        previous = trigger.get_next_fire_time(previous, now)
        assert previous.strftime("%d %H:%M") == slot
        assert previous.tzinfo == ZoneInfo("Asia/Yekaterinburg")


@pytest.mark.parametrize(
    ("start", "window_start", "window_end", "first", "following"),
    [
        ("2026-03-29", "02:30", "04:30", "29 03:00+0200", "29 03:30+0200"),
        ("2026-03-29", "02:00", "04:00", "29 03:00+0200", "29 04:00+0200"),
        ("2026-03-29", "02:15", "02:45", "30 02:15+0200", "31 02:15+0200"),
        ("2026-10-25", "02:30", "04:30", "25 02:30+0200", "25 03:30+0100"),
    ],
)
def test_hourly_window_resolves_dst_without_duplicates_or_out_of_range_times(
    start, window_start, window_end, first, following
) -> None:
    selected = datetime.fromisoformat(start)
    trigger = scheduler_module.build_reminder_trigger(
        schedule_type="every_hours",
        start_at=selected,
        timezone_name="Europe/Berlin",
        interval_hours=1,
        window_start=window_start,
        window_end=window_end,
    )
    initial = trigger.get_next_fire_time(None, selected.replace(tzinfo=timezone.utc))
    assert initial.strftime("%d %H:%M%z") == first
    second = trigger.get_next_fire_time(initial, initial)
    assert second.strftime("%d %H:%M%z") == following
    after_restart = trigger.get_next_fire_time(
        None, initial.astimezone(timezone.utc) + timedelta(seconds=1)
    )
    assert after_restart.isoformat() == second.isoformat()


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        ("2026-10-25T02:30:59.999999+02:00", True),
        ("2026-10-25T02:31:00+02:00", False),
        ("2026-10-25T02:00:00+01:00", False),
        ("2026-10-25T02:30:00+01:00", False),
        ("2026-03-29T03:00:00+02:00", False),
    ],
)
def test_hourly_window_does_not_reopen_or_extend_past_missing_end(
    instant, expected
) -> None:
    zone = ZoneInfo("Europe/Berlin")
    now = datetime.fromisoformat(instant).astimezone(timezone.utc)
    fields = dict(
        timezone_name=zone.key,
        interval_hours=1,
        window_start="01:30",
        window_end="02:30",
    )
    assert is_within_hourly_window(now, zone, "01:30", "02:30") is expected
    # 00:30 UTC is the last planned slot on both dates, at local 01:30 in
    # spring and the first 02:30 in autumn.
    scheduled = now.replace(hour=0, minute=30, second=0, microsecond=0)
    assert (
        is_current_hourly_occurrence(scheduled_for_utc=scheduled, now=now, **fields)
        is expected
    )
    reminder = replace(
        build_reminder_data(
            schedule_type="every_hours",
            interval_days=None,
            start_at=scheduled.astimezone(zone),
            tracking_started_at=scheduled,
        ),
        **fields,
    )
    due = scheduler_module.get_latest_unhandled_run_at(reminder, now=now)
    assert due == (scheduled if expected else None)


def test_hourly_window_respects_local_start_during_repeated_hour() -> None:
    zone = ZoneInfo("Europe/Berlin")
    first = datetime.fromisoformat("2026-10-25T02:15:00+02:00")
    second = datetime.fromisoformat("2026-10-25T02:15:00+01:00")
    assert not is_within_hourly_window(first, zone, "02:30", "04:00")
    assert not is_within_hourly_window(second, zone, "02:30", "04:00")
    assert is_within_hourly_window(second.replace(minute=45), zone, "02:30", "04:00")


def test_hourly_window_uses_only_first_start_even_with_second_fold_offset() -> None:
    first = datetime.fromisoformat("2026-10-25T02:30:00+02:00")
    second = datetime.fromisoformat("2026-10-25T02:30:00+01:00")
    trigger = scheduler_module.build_reminder_trigger(
        schedule_type="every_hours",
        interval_hours=1,
        window_start="02:30",
        window_end="04:00",
        start_at=second,
        timezone_name="Europe/Berlin",
    )
    assert trigger.get_next_fire_time(None, first).isoformat() == first.isoformat()
    following = trigger.get_next_fire_time(None, second)
    assert following.isoformat() == "2026-10-25T03:30:00+01:00"


@pytest.mark.parametrize("timezone_name", ["UTC", "Etc/GMT-4"])
def test_hourly_recovery_includes_first_representable_instant(timezone_name) -> None:
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    # At UTC+04, midnight itself falls before year 1 in UTC but 04:00 is valid.
    reminder = replace(
        build_reminder_data(
            schedule_type="every_hours",
            interval_days=None,
            timezone_name=timezone_name,
            start_at=earliest.astimezone(ZoneInfo(timezone_name)),
            tracking_started_at=earliest,
        ),
        interval_hours=4,
        window_start="00:00",
        window_end="08:00",
    )
    assert (
        scheduler_module.get_latest_unhandled_run_at(reminder, now=earliest) == earliest
    )


def test_reconciler_only_replaces_missing_or_stale_revision_job(monkeypatch) -> None:
    database_module.init_db()

    class ReconcileScheduler(FakeScheduler):
        current_job = SimpleNamespace(name="reminder-revision:1")

        def get_job(self, job_id: str):
            return self.current_job

    fake_scheduler = ReconcileScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    reminder = build_reminder_data(
        reminder_id=2,
        revision=2,
        start_at=datetime(2026, 7, 2, 10, 0),
    )
    now = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: reminder,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda reminder_row: reminder_row,
    )

    assert scheduler_module.reconcile_reminder_job(FakeBot(), reminder, now=now)
    assert len(fake_scheduler.jobs) == 1
    assert fake_scheduler.jobs[0]["name"] == "reminder-revision:2"

    fake_scheduler.current_job = SimpleNamespace(name="reminder-revision:2")
    assert not scheduler_module.reconcile_reminder_job(
        FakeBot(),
        reminder,
        now=now,
    )
    assert len(fake_scheduler.jobs) == 1

    fake_scheduler.current_job = SimpleNamespace(name="reminder-revision:3")
    assert not scheduler_module.reconcile_reminder_job(
        FakeBot(),
        reminder,
        now=now,
    )
    assert len(fake_scheduler.jobs) == 1


def test_stale_reconciler_waits_for_update_and_reloads_canonical_revision(
    monkeypatch,
) -> None:
    class ReconcileScheduler(FakeScheduler):
        current_job = SimpleNamespace(name="reminder-revision:1")

        def get_job(self, job_id: str):
            return self.current_job

    reminder_id = 42
    stale_reminder = build_reminder_data(reminder_id=reminder_id, revision=1)
    canonical_reminder = build_reminder_data(reminder_id=reminder_id, revision=2)
    fake_scheduler = ReconcileScheduler()
    canonical_read = Event()
    reconcile_call_started = Event()
    update_schedule_started = Event()
    release_update_schedule = Event()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(reminder_service_module, "scheduler", fake_scheduler)

    reminder_state = {"value": stale_reminder}
    monkeypatch.setattr(
        reminder_service_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: reminder_state["value"],
    )

    def update_reminder_in_db(**kwargs: object) -> bool:
        assert kwargs["expected_revision"] == 1
        reminder_state["value"] = canonical_reminder
        return True

    def schedule_updated_reminder(**kwargs: object) -> None:
        assert kwargs["reminder_revision"] == 2
        update_schedule_started.set()
        assert release_update_schedule.wait(timeout=2)
        fake_scheduler.current_job = SimpleNamespace(name="reminder-revision:2")

    monkeypatch.setattr(
        reminder_service_module,
        "update_reminder_in_db",
        update_reminder_in_db,
    )
    monkeypatch.setattr(
        reminder_service_module,
        "schedule_reminder",
        schedule_updated_reminder,
    )

    def get_canonical_reminder(requested_reminder_id: int):
        assert requested_reminder_id == reminder_id
        canonical_read.set()
        return reminder_state["value"]

    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        get_canonical_reminder,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda reminder_row: reminder_row,
    )

    def reconcile() -> bool:
        reconcile_call_started.set()
        return scheduler_module.reconcile_reminder_job(
            FakeBot(),
            stale_reminder,
            now=datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        update = executor.submit(
            reminder_service_module.update_active_reminder_for_chat,
            bot=FakeBot(),
            reminder_id=reminder_id,
            chat_id=100,
            data=ReminderCreateData(
                reminder_text="Обновлённое напоминание",
                schedule_type="once",
                start_at=datetime(2099, 7, 2, 10, 0),
                timezone_name="UTC",
            ),
            expected_revision=1,
        )
        assert update_schedule_started.wait(timeout=2)
        reconciliation = executor.submit(reconcile)
        assert reconcile_call_started.wait(timeout=2)
        assert not canonical_read.wait(timeout=0.1)
        release_update_schedule.set()
        updated_reminder = update.result(timeout=2)
        assert reconciliation.result(timeout=2) is False

    assert updated_reminder == canonical_reminder
    assert canonical_read.is_set()
    assert fake_scheduler.jobs == []


def test_stale_reconciler_after_delete_removes_zombie_job(monkeypatch) -> None:
    delete_cleanup_started = Event()
    release_delete_cleanup = Event()

    class ReconcileScheduler(FakeScheduler):
        def __init__(self) -> None:
            super().__init__()
            self.current_job = SimpleNamespace(name="reminder-revision:1")
            self.removed_job_ids: list[str] = []

        def get_job(self, job_id: str):
            return self.current_job

        def remove_job(self, job_id: str) -> None:
            self.removed_job_ids.append(job_id)
            if len(self.removed_job_ids) == 1:
                delete_cleanup_started.set()
                assert release_delete_cleanup.wait(timeout=2)
                raise RuntimeError("simulated scheduler cleanup race")
            self.current_job = None

    reminder_id = 42
    stale_reminder = build_reminder_data(reminder_id=reminder_id, revision=1)
    fake_scheduler = ReconcileScheduler()
    canonical_read = Event()
    reconcile_call_started = Event()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(reminder_service_module, "scheduler", fake_scheduler)

    reminder_state = {"value": stale_reminder}

    def delete_reminder_in_db(*args, **kwargs) -> bool:
        reminder_state["value"] = None
        return True

    monkeypatch.setattr(
        reminder_service_module,
        "delete_active_reminder_for_chat_in_db",
        delete_reminder_in_db,
    )

    def get_deleted_reminder(requested_reminder_id: int):
        assert requested_reminder_id == reminder_id
        canonical_read.set()
        return reminder_state["value"]

    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        get_deleted_reminder,
    )

    def reconcile() -> bool:
        reconcile_call_started.set()
        return scheduler_module.reconcile_reminder_job(
            FakeBot(),
            stale_reminder,
            now=datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        deletion = executor.submit(
            reminder_service_module.delete_active_reminder_for_chat,
            reminder_id,
            100,
            expected_revision=1,
        )
        assert delete_cleanup_started.wait(timeout=2)
        reconciliation = executor.submit(reconcile)
        assert reconcile_call_started.wait(timeout=2)
        assert not canonical_read.wait(timeout=0.1)
        release_delete_cleanup.set()
        assert deletion.result(timeout=2) is True
        assert reconciliation.result(timeout=2) is True

    assert canonical_read.is_set()
    assert fake_scheduler.removed_job_ids == [str(reminder_id), str(reminder_id)]


def test_schedule_every_week_reminder_registers_selected_calendar_interval(monkeypatch):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    start_at = datetime(2026, 6, 8, 12, 12)

    schedule_reminder(
        bot=FakeBot(),
        reminder_id=3,
        schedule_type="every_week",
        start_at=start_at,
        interval_weeks=2,
    )

    job = fake_scheduler.jobs[0]

    expected = start_at.replace(tzinfo=ZoneInfo("Asia/Yekaterinburg"))
    assert job["trigger"].get_next_fire_time(None, expected) == expected
    assert job["trigger"].get_next_fire_time(
        expected, expected
    ) == expected + timedelta(weeks=2)
    assert job["id"] == "3"


def test_schedule_monthly_weekday_reminder_registers_selected_weekday(monkeypatch):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    start_at = datetime(2026, 6, 1, 12, 12)

    schedule_reminder(
        bot=FakeBot(),
        reminder_id=4,
        schedule_type="monthly_weekday",
        start_at=start_at,
        month_week_number=1,
        day_of_week="MON",
    )

    job = fake_scheduler.jobs[0]

    local_timezone = ZoneInfo("Asia/Yekaterinburg")
    expected = start_at.replace(tzinfo=local_timezone)
    assert job["trigger"].get_next_fire_time(None, expected) == expected
    assert job["trigger"].get_next_fire_time(expected, expected) == datetime(
        2026, 7, 6, 12, 12, tzinfo=local_timezone
    )
    assert job["id"] == "4"


def test_schedule_monthly_weekday_requires_month_week_number_and_day() -> None:
    with pytest.raises(
        ValueError, match="month_week_number and day_of_week are required"
    ):
        schedule_reminder(
            bot=FakeBot(),
            reminder_id=5,
            schedule_type="monthly_weekday",
            start_at=datetime(2026, 6, 1, 12, 12),
        )


def test_schedule_unknown_type_raises_error() -> None:
    with pytest.raises(ValueError, match="Unknown schedule_type"):
        schedule_reminder(
            bot=FakeBot(),
            reminder_id=6,
            schedule_type="unknown",
            start_at=datetime(2026, 6, 1, 12, 12),
        )


@pytest.mark.parametrize(
    ("reminder", "now", "expected"),
    [
        (
            build_reminder_data(
                schedule_type="once",
                start_at=datetime(2026, 7, 10, 10, 0),
                tracking_started_at=datetime(2026, 7, 10, 10, 0, tzinfo=timezone.utc),
                interval_days=None,
            ),
            datetime(2026, 7, 10, 10, 1, tzinfo=timezone.utc),
            datetime(2026, 7, 10, 10, 0, tzinfo=timezone.utc),
        ),
        (
            build_reminder_data(
                schedule_type="every_days",
                start_at=datetime(2026, 7, 1, 10, 0),
                interval_days=2,
            ),
            datetime(2026, 7, 8, 12, 0, tzinfo=timezone.utc),
            datetime(2026, 7, 7, 10, 0, tzinfo=timezone.utc),
        ),
        (
            build_reminder_data(
                schedule_type="every_week",
                start_at=datetime(2026, 7, 6, 10, 0),
                timezone_name="Asia/Yekaterinburg",
                tracking_started_at=datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc),
                interval_days=None,
                interval_weeks=1,
                day_of_week="MON",
            ),
            datetime(2026, 7, 20, 6, 0, tzinfo=timezone.utc),
            datetime(2026, 7, 20, 5, 0, tzinfo=timezone.utc),
        ),
        (
            build_reminder_data(
                schedule_type="monthly_day",
                start_at=datetime(2026, 1, 31, 10, 0),
                tracking_started_at=datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
                interval_days=None,
                month_day=31,
            ),
            datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 3, 31, 10, 0, tzinfo=timezone.utc),
        ),
        (
            build_reminder_data(
                schedule_type="monthly_weekday",
                start_at=datetime(2026, 6, 1, 10, 0),
                interval_days=None,
                month_week_number=5,
                day_of_week="MON",
            ),
            datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 8, 31, 10, 0, tzinfo=timezone.utc),
        ),
        (
            build_reminder_data(
                schedule_type="yearly_date",
                start_at=datetime(2024, 2, 29, 10, 0),
                tracking_started_at=datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc),
                interval_days=None,
            ),
            datetime(2028, 3, 1, 0, 0, tzinfo=timezone.utc),
            datetime(2028, 2, 29, 10, 0, tzinfo=timezone.utc),
        ),
    ],
)
def test_get_latest_unhandled_run_at_supports_all_schedule_types(
    reminder,
    now,
    expected,
) -> None:
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            reminder,
            now=now,
        )
        == expected
    )


def test_get_latest_unhandled_run_at_excludes_watermark_and_old_once() -> None:
    watermark = datetime(2026, 7, 3, 10, 0, tzinfo=timezone.utc)
    repeating = build_reminder_data(last_handled_at=watermark)
    old_once = build_reminder_data(
        schedule_type="once",
        start_at=datetime(2026, 6, 30, 10, 0),
        tracking_started_at=datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc),
        interval_days=None,
    )
    handled_once = build_reminder_data(
        schedule_type="once",
        start_at=watermark.replace(tzinfo=None),
        last_handled_at=watermark,
        interval_days=None,
    )

    assert (
        scheduler_module.get_latest_unhandled_run_at(
            repeating,
            now=datetime(2026, 7, 3, 11, 0, tzinfo=timezone.utc),
        )
        is None
    )
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            old_once,
            now=datetime(2026, 7, 3, 11, 0, tzinfo=timezone.utc),
        )
        is None
    )
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            handled_once,
            now=watermark + timedelta(hours=1),
        )
        is None
    )


@pytest.mark.parametrize("schedule_type", ["once", "every_days"])
def test_get_latest_unhandled_run_at_includes_occurrence_due_now(
    schedule_type,
) -> None:
    now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)
    reminder = build_reminder_data(
        schedule_type=schedule_type,
        start_at=now.replace(tzinfo=None),
        interval_days=None if schedule_type == "once" else 1,
    )

    assert scheduler_module.get_latest_unhandled_run_at(reminder, now=now) == now


def test_hourly_window_restart_at_night_schedules_next_morning(
    monkeypatch, tmp_path, scheduler_clock
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", scheduler)
    monkeypatch.setattr(database_module, "datetime", scheduler_clock)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        interval_hours=4,
        window_start="08:00",
        window_end="22:00",
        start_at=datetime(2026, 7, 18, 17, 0),
        timezone="Asia/Yekaterinburg",
    )
    bot = FakeBot()
    scheduler_clock.current = datetime.fromisoformat("2026-07-18T18:00:00Z")
    asyncio.run(scheduler_module.restore_active_reminders(bot))
    assert bot.messages == []
    [job] = [entry for entry in scheduler.jobs if entry["id"] == str(reminder_id)]
    next_morning = datetime.fromisoformat("2026-07-19T08:00:00+05:00")
    assert job["next_run_time"] == next_morning
    assert job["trigger"].get_next_fire_time(next_morning, next_morning) == (
        next_morning + timedelta(hours=4)
    )
    scheduler_clock.current = bot.sent_at = next_morning.astimezone(timezone.utc)
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))
    assert [message["text"] for message in bot.messages] == ["🔔 Перерыв"]


def test_hourly_catchup_seconds_before_next_slot_delivers_both(
    monkeypatch, tmp_path, scheduler_clock
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(scheduler_module, "scheduler", FakeScheduler())
    monkeypatch.setattr(database_module, "datetime", scheduler_clock)
    start = scheduler_clock.current = datetime(2026, 7, 18, 8, tzinfo=timezone.utc)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        interval_hours=1,
        window_start="08:00",
        window_end="09:00",
        start_at=start,
        timezone="UTC",
    )
    bot = FakeBot()
    next_slot = start + timedelta(hours=1)
    scheduler_clock.current = bot.sent_at = next_slot - timedelta(seconds=2)
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))
    assert len(bot.messages) == 1
    scheduler_clock.current = bot.sent_at = next_slot
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))
    assert len(bot.messages) == 2


def test_hourly_recovery_keeps_phase_after_a_long_outage() -> None:
    start = datetime(2000, 1, 1, 9, 15, tzinfo=timezone.utc)
    reminder = replace(
        build_reminder_data(
            schedule_type="every_hours",
            interval_days=None,
            start_at=start,
            tracking_started_at=start,
        ),
        interval_hours=5,
    )
    due = start + timedelta(hours=5 * 100_001)
    now = due + timedelta(minutes=40)
    assert scheduler_module.get_latest_unhandled_run_at(reminder, now=now) == due
    handled = replace(reminder, last_handled_scheduled_for_utc=due)
    assert scheduler_module.get_latest_unhandled_run_at(handled, now=now) is None
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            replace(reminder, delivery_resumed_at_utc=due), now=now
        )
        is None
    )


@pytest.mark.parametrize(
    ("local_now", "expected"),
    [
        ("07:59:59", None),
        ("08:00:00", "08:00"),
        ("19:45:00", "16:00"),
        ("20:00:59", "20:00"),
        ("20:01:00", None),
        ("23:59:59", None),
    ],
)
def test_hourly_catchup_only_inside_current_local_window(local_now, expected):
    reminder = replace(
        build_reminder_data(
            schedule_type="every_hours",
            interval_days=None,
            timezone_name="Asia/Yekaterinburg",
        ),
        interval_hours=4,
        window_start="08:00",
        window_end="20:00",
    )
    now = datetime.fromisoformat(f"2026-07-20T{local_now}+05:00")
    due = scheduler_module.get_latest_unhandled_run_at(reminder, now=now)
    assert due == (
        datetime.fromisoformat(f"2026-07-20T{expected}+05:00") if expected else None
    )


def test_get_latest_unhandled_run_at_handles_dst() -> None:
    reminder = build_reminder_data(
        schedule_type="every_days",
        start_at=datetime(2026, 3, 28, 2, 30),
        timezone_name="Europe/Berlin",
        tracking_started_at=datetime(2026, 3, 27, 0, 0, tzinfo=timezone.utc),
    )

    assert scheduler_module.get_latest_unhandled_run_at(
        reminder,
        now=datetime(2026, 3, 29, 2, 0, tzinfo=timezone.utc),
    ) == datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc)


@pytest.fixture(
    params=[
        (season, schedule_type)
        for season in ("spring", "fall")
        for schedule_type in (
            "once",
            "every_days",
            "every_week",
            "monthly_day",
            "monthly_weekday",
            "yearly_date",
        )
    ],
    ids=lambda case: "-".join(case),
)
def dst_calendar_case(request):
    season, schedule_type = request.param
    spring = season == "spring"
    start_at = datetime.fromisoformat(
        "2026-03-29T02:30:00+01:00" if spring else "2026-10-25T02:30:00+02:00"
    )
    fields = {
        "once": {},
        "every_days": {"interval_days": 1},
        "every_week": {"interval_weeks": 1, "day_of_week": "SUN"},
        "monthly_day": {"month_day": 29 if spring else 25},
        "monthly_weekday": {
            "month_week_number": 5 if spring else 4,
            "day_of_week": "SUN",
        },
        "yearly_date": {},
    }[schedule_type]
    following_dates = {
        "once": (None, None),
        "every_days": ("2026-03-30T00:30:00+00:00", "2026-10-26T01:30:00+00:00"),
        "every_week": ("2026-04-05T00:30:00+00:00", "2026-11-01T01:30:00+00:00"),
        "monthly_day": ("2026-04-29T00:30:00+00:00", "2026-11-25T01:30:00+00:00"),
        "monthly_weekday": (
            "2026-05-31T00:30:00+00:00",
            "2026-11-22T01:30:00+00:00",
        ),
        "yearly_date": ("2027-03-29T00:30:00+00:00", "2027-10-25T00:30:00+00:00"),
    }
    following = following_dates[schedule_type][0 if spring else 1]
    return SimpleNamespace(
        season=season,
        fields=fields,
        args={
            "schedule_type": schedule_type,
            "start_at": start_at,
            "timezone_name": "Europe/Berlin",
            **fields,
        },
        expected=datetime.fromisoformat(
            "2026-03-29T01:00:00+00:00" if spring else "2026-10-25T00:30:00+00:00"
        ),
        following=datetime.fromisoformat(following) if following else None,
    )


def test_registered_trigger_preview_and_catchup_share_dst_rules(
    monkeypatch, dst_calendar_case
) -> None:
    case = dst_calendar_case
    # Register a real APScheduler job, without starting a loop or sending a message.
    runtime = AsyncIOScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler_module, "scheduler", runtime)
    schedule_reminder(bot=FakeBot(), reminder_id=1, **case.args)
    trigger = runtime.get_job("1").trigger
    before = case.expected - timedelta(minutes=45)

    first = trigger.get_next_fire_time(None, before)
    assert first.astimezone(timezone.utc) == case.expected
    assert first.fold == 0
    following = trigger.get_next_fire_time(first, first)
    assert (following.astimezone(timezone.utc) if following else None) == case.following
    preview = scheduler_module.get_next_run_at_for_schedule(**case.args, now=before)
    assert preview.astimezone(timezone.utc) == case.expected
    if case.following is not None:
        # Starting/restarting between the first and second fall-back 02:30 must
        # not manufacture a second occurrence for the same local calendar date.
        restarted = trigger.get_next_fire_time(
            None, case.expected + timedelta(seconds=1)
        )
        assert restarted.astimezone(timezone.utc) == case.following

    reminder = build_reminder_data(
        **case.args,
        tracking_started_at=case.expected - timedelta(days=1),
    )
    after = case.expected + timedelta(hours=1)
    assert scheduler_module.get_latest_unhandled_run_at(reminder, now=after) == (
        case.expected
    )
    reminder = replace(reminder, last_handled_scheduled_for_utc=case.expected)
    assert scheduler_module.get_latest_unhandled_run_at(reminder, now=after) is None


@pytest.mark.parametrize("first_delivery", ["live", "restore"])
def test_dst_delivery_and_restoration_preserve_anchor_and_do_not_duplicate(
    monkeypatch, tmp_path, scheduler_clock, dst_calendar_case, first_delivery
) -> None:
    case = dst_calendar_case
    use_scheduler_test_db(monkeypatch, tmp_path)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Календарное время",
        schedule_type=case.args["schedule_type"],
        start_at=case.args["start_at"],
        timezone="Europe/Berlin",
        **case.fields,
    )
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminders SET delivery_tracking_started_at_utc = ? WHERE id = ?",
            (
                database_module.format_utc_datetime(case.expected - timedelta(days=1)),
                reminder_id,
            ),
        )
    original = database_module.get_reminder_from_db(reminder_id)
    scheduler_clock.current = case.expected + timedelta(minutes=10)
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    bot = FakeBot()
    bot.sent_at = scheduler_clock.current

    if first_delivery == "live":
        asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    else:
        asyncio.run(scheduler_module.restore_active_reminders(bot))
    assert len(bot.messages) == 1
    saved = database_module.get_reminder_from_db(reminder_id)
    assert saved["last_handled_scheduled_for_utc"] == (
        database_module.format_utc_datetime(case.expected)
    )
    assert (saved["start_at"], saved["timezone"], saved["revision"]) == (
        original["start_at"],
        original["timezone"],
        original["revision"],
    )

    # The repeated autumn wall time is one hour later in UTC. Both a live
    # callback and another restart must respect the already handled occurrence.
    scheduler_clock.current = case.expected + timedelta(hours=1, minutes=10)
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    asyncio.run(scheduler_module.restore_active_reminders(bot))
    assert len(bot.messages) == 1
    regular_jobs = [job for job in fake_scheduler.jobs if job["id"] == str(reminder_id)]
    if case.following is not None:
        assert regular_jobs
        assert (
            regular_jobs[-1]["next_run_time"].astimezone(timezone.utc) == case.following
        )
        actual_next = regular_jobs[-1]["trigger"].get_next_fire_time(
            None, scheduler_clock.current
        )
        assert actual_next.astimezone(timezone.utc) == case.following


@pytest.mark.parametrize("season", ["spring", "fall"])
@pytest.mark.parametrize(
    ("schedule_type", "fields", "days"),
    [
        ("every_days", {"interval_days": 1}, 1),
        ("every_days", {"interval_days": 2}, 2),
        ("every_week", {"interval_weeks": 1}, 7),
        ("every_week", {"interval_weeks": 2}, 14),
    ],
)
def test_calendar_intervals_keep_local_time_and_original_phase(
    season, schedule_type, fields, days
) -> None:
    local_timezone = ZoneInfo("Europe/Berlin")
    transition_day = (
        datetime(2026, 3, 29, 9, tzinfo=local_timezone)
        if season == "spring"
        else datetime(2026, 10, 25, 9, tzinfo=local_timezone)
    )
    selected = transition_day - timedelta(days=days)
    trigger = scheduler_module.build_reminder_trigger(
        schedule_type=schedule_type,
        start_at=datetime.fromisoformat(selected.isoformat()),
        timezone_name="Europe/Berlin",
        **fields,
    )
    first = trigger.get_next_fire_time(None, selected)
    following = trigger.get_next_fire_time(first, first)

    assert following.isoformat() == transition_day.isoformat()
    actual_interval = following.astimezone(timezone.utc) - first.astimezone(
        timezone.utc
    )
    assert actual_interval == timedelta(
        days=days, hours=-1 if season == "spring" else 1
    )


@pytest.mark.parametrize(
    ("schedule_type", "fields"),
    [
        ("every_hours", {"interval_hours": 24}),
        (
            "every_hours",
            {"interval_hours": 4, "window_start": "09:00", "window_end": "12:00"},
        ),
        ("every_days", {"interval_days": 1}),
        ("every_week", {"interval_weeks": 1}),
        ("monthly_day", {"month_day": 31}),
        ("yearly_date", {}),
    ],
)
def test_calendar_trigger_stops_after_last_representable_occurrence(
    schedule_type, fields
) -> None:
    selected = datetime(9999, 12, 31, 9, tzinfo=ZoneInfo("Europe/Berlin"))
    trigger = scheduler_module.build_reminder_trigger(
        schedule_type=schedule_type,
        start_at=selected,
        timezone_name="Europe/Berlin",
        **fields,
    )
    first = trigger.get_next_fire_time(None, selected)

    assert first.isoformat() == "9999-12-31T09:00:00+01:00"
    assert trigger.get_next_fire_time(first, first) is None
    assert trigger.get_next_fire_time(None, first + timedelta(hours=1)) is None


def test_calendar_trigger_handles_search_at_earliest_representable_date() -> None:
    trigger = scheduler_module.build_reminder_trigger(
        schedule_type="every_days",
        interval_days=1,
        start_at=datetime(1, 1, 1, 9, tzinfo=timezone.utc),
        timezone_name="UTC",
    )

    assert trigger.get_next_fire_time(
        None, datetime.min.replace(tzinfo=timezone.utc)
    ) == (datetime(1, 1, 1, 9, tzinfo=timezone.utc))
    assert (
        trigger.get_next_fire_time(
            datetime.max.replace(tzinfo=timezone.utc),
            datetime.max.replace(tzinfo=timezone.utc),
        )
        is None
    )


@pytest.fixture(
    params=[
        (
            "every_days",
            1,
            "2026-10-24T09:00:00+02:00",
            "2026-10-25T07:00:00+00:00",
            "2026-10-25T08:00:00+00:00",
            "2026-10-26T08:00:00+00:00",
        ),
        (
            "every_days",
            2,
            "2026-10-23T09:00:00+02:00",
            "2026-10-25T07:00:00+00:00",
            "2026-10-25T08:00:00+00:00",
            "2026-10-27T08:00:00+00:00",
        ),
        (
            "every_week",
            1,
            "2026-10-18T09:00:00+02:00",
            "2026-10-25T07:00:00+00:00",
            "2026-10-25T08:00:00+00:00",
            "2026-11-01T08:00:00+00:00",
        ),
        (
            "every_days",
            1,
            "2026-10-24T00:30:00+02:00",
            "2026-10-25T22:30:00+00:00",
            "2026-10-25T23:30:00+00:00",
            "2026-10-26T23:30:00+00:00",
        ),
        (
            "every_week",
            2,
            "2026-10-12T00:30:00+02:00",
            "2026-10-25T22:30:00+00:00",
            "2026-10-25T23:30:00+00:00",
            "2026-11-08T23:30:00+00:00",
        ),
    ],
    ids=["daily", "every-two-days", "weekly", "daily-midnight", "fortnight-midnight"],
)
def legacy_interval_case(request):
    schedule_type, interval, anchor, handled, canonical, following = request.param
    fields = {
        "interval_days" if schedule_type == "every_days" else "interval_weeks": interval
    }
    return SimpleNamespace(
        args={
            "schedule_type": schedule_type,
            "start_at": datetime.fromisoformat(anchor),
            "timezone_name": "Europe/Berlin",
            **fields,
        },
        fields=fields,
        handled=datetime.fromisoformat(handled),
        canonical=datetime.fromisoformat(canonical),
        following=datetime.fromisoformat(following),
    )


def test_legacy_interval_watermark_covers_same_calendar_occurrence(
    legacy_interval_case,
) -> None:
    case = legacy_interval_case
    reminder = build_reminder_data(**case.args, last_handled_at=case.handled)

    assert (
        scheduler_module.get_latest_unhandled_run_at(
            reminder, now=case.canonical - timedelta(minutes=45)
        )
        is None
    )
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            reminder, now=case.canonical + timedelta(minutes=15)
        )
        is None
    )
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            reminder, now=case.following + timedelta(minutes=15)
        )
        == case.following
    )
    assert reminder.last_handled_scheduled_for_utc == case.handled


def test_nonlegacy_watermark_does_not_cover_later_calendar_occurrence(
    legacy_interval_case,
) -> None:
    case = legacy_interval_case
    reminder = build_reminder_data(
        **case.args, last_handled_at=case.canonical - timedelta(minutes=15)
    )

    assert (
        scheduler_module.get_latest_unhandled_run_at(
            reminder, now=case.canonical + timedelta(minutes=15)
        )
        == case.canonical
    )
    reminder = replace(reminder, last_handled_scheduled_for_utc=case.canonical)
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            reminder, now=case.following + timedelta(minutes=15)
        )
        == case.following
    )


@pytest.mark.parametrize("after_new_time", [False, True], ids=["before", "after"])
def test_restore_and_reconcile_do_not_repeat_legacy_interval_delivery(
    monkeypatch, tmp_path, scheduler_clock, legacy_interval_case, after_new_time
) -> None:
    case = legacy_interval_case
    use_scheduler_test_db(monkeypatch, tmp_path)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Уже доставлено по старому интервалу",
        schedule_type=case.args["schedule_type"],
        start_at=case.args["start_at"],
        timezone="Europe/Berlin",
        **case.fields,
    )
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminders SET last_handled_scheduled_for_utc = ? WHERE id = ?",
            (database_module.format_utc_datetime(case.handled), reminder_id),
        )
    original = dict(database_module.get_reminder_from_db(reminder_id))
    scheduler_clock.current = case.canonical + timedelta(
        minutes=15 if after_new_time else -45
    )
    runtime = AsyncIOScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler_module, "scheduler", runtime)
    bot = FakeBot()

    asyncio.run(scheduler_module.restore_active_reminders(bot))
    assert bot.messages == []
    assert (
        runtime.get_job(str(reminder_id)).next_run_time.astimezone(timezone.utc)
        == case.following
    )
    assert dict(database_module.get_reminder_from_db(reminder_id)) == original

    runtime.remove_job(str(reminder_id))
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_reminder_from_db(reminder_id)
    )
    assert scheduler_module.reconcile_reminder_job(
        bot, reminder, now=scheduler_clock.current
    )
    assert (
        runtime.get_job(str(reminder_id)).next_run_time.astimezone(timezone.utc)
        == case.following
    )
    scheduler_clock.current = case.canonical + timedelta(minutes=15)
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    assert bot.messages == []
    assert dict(database_module.get_reminder_from_db(reminder_id)) == original

    scheduler_clock.current = case.following + timedelta(minutes=15)
    bot.sent_at = scheduler_clock.current
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    assert len(bot.messages) == 1
    assert database_module.get_reminder_from_db(reminder_id)[
        "last_handled_scheduled_for_utc"
    ] == database_module.format_utc_datetime(case.following)


@pytest.mark.parametrize(
    ("tracking_delta", "expected_minute"),
    [(-1, 0), (0, 0), (1, 60), (60, 60), (61, None)],
)
def test_stored_once_second_fold_respects_tracking_boundaries(
    tracking_delta, expected_minute
) -> None:
    first = datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)
    reminder = build_reminder_data(
        schedule_type="once",
        start_at=datetime.fromisoformat("2026-10-25T02:30:00+01:00"),
        timezone_name="Europe/Berlin",
        tracking_started_at=first + timedelta(minutes=tracking_delta),
        interval_days=None,
    )
    assert scheduler_module.get_latest_unhandled_run_at(
        reminder, now=first + timedelta(hours=2)
    ) == (
        first + timedelta(minutes=expected_minute)
        if expected_minute is not None
        else None
    )
    assert (
        scheduler_module.get_next_run_at_for_schedule(
            schedule_type="once",
            start_at=reminder.start_at,
            timezone_name=reminder.timezone_name,
            now=first - timedelta(minutes=1),
        ).astimezone(timezone.utc)
        == first
    )


@pytest.mark.parametrize("delivery", ["live_at_due", "restore_after_due"])
@pytest.mark.parametrize(
    "requires_completion", [False, True], ids=["plain", "completion"]
)
def test_restore_once_created_between_folds_delivers_at_stored_second_occurrence(
    monkeypatch, tmp_path, scheduler_clock, delivery, requires_completion
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(completion_service_module, "datetime", scheduler_clock)
    start_at = datetime.fromisoformat("2026-10-25T02:30:00+01:00")
    due = start_at.astimezone(timezone.utc)
    tracked_from = due - timedelta(minutes=20)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Вторые 02:30",
        schedule_type="once",
        start_at=start_at,
        timezone="Europe/Berlin",
        requires_completion=requires_completion,
        repeat_interval_minutes=60 if requires_completion else None,
    )
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminders SET delivery_tracking_started_at_utc = ? WHERE id = ?",
            (database_module.format_utc_datetime(tracked_from), reminder_id),
        )
    runtime = AsyncIOScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler_module, "scheduler", runtime)
    bot = FakeBot()
    scheduler_clock.current = due - timedelta(minutes=1)
    asyncio.run(scheduler_module.restore_active_reminders(bot))
    job = runtime.get_job(str(reminder_id))
    assert job.next_run_time.astimezone(timezone.utc) == due
    assert (
        job.trigger.get_next_fire_time(None, scheduler_clock.current).astimezone(
            timezone.utc
        )
        == due
    )
    assert not bot.messages

    runtime.remove_job(str(reminder_id))
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))
    assert scheduler_module.get_next_run_at(reminder_id).astimezone(timezone.utc) == due
    assert not bot.messages

    scheduler_clock.current = due
    if delivery == "live_at_due":
        bot.sent_at = scheduler_clock.current
        asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    else:
        scheduler_clock.current += timedelta(minutes=1)
        bot.sent_at = scheduler_clock.current
        asyncio.run(scheduler_module.restore_active_reminders(bot))
    assert len(bot.messages) == 1
    row = database_module.get_reminder_from_db(reminder_id)
    assert row["status"] == ("active" if requires_completion else "sent")
    assert row["last_handled_scheduled_for_utc"] == database_module.format_utc_datetime(
        due
    )
    assert row["start_at"] == start_at.isoformat()

    runtime.remove_job(str(reminder_id))
    asyncio.run(scheduler_module.restore_active_reminders(bot))
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))
    assert runtime.get_job(str(reminder_id)) is None
    assert len(bot.messages) == 1


def test_legacy_spring_watermark_is_not_moved_backwards() -> None:
    handled = datetime(2026, 3, 29, 8, tzinfo=timezone.utc)
    reminder = build_reminder_data(
        start_at=datetime.fromisoformat("2026-03-28T09:00:00+01:00"),
        timezone_name="Europe/Berlin",
        last_handled_at=handled,
    )

    assert scheduler_module.get_effective_handled_scheduled_for(reminder) == handled
    assert (
        scheduler_module.get_latest_unhandled_run_at(
            reminder, now=handled + timedelta(minutes=15)
        )
        is None
    )
    assert scheduler_module.get_latest_unhandled_run_at(
        reminder, now=datetime(2026, 3, 30, 7, 15, tzinfo=timezone.utc)
    ) == datetime(2026, 3, 30, 7, tzinfo=timezone.utc)


def test_reconcile_new_revision_does_not_inherit_legacy_interval_watermark(
    monkeypatch, tmp_path
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    data = {
        "chat_id": 100,
        "reminder_text": "Расписание изменено",
        "schedule_type": "every_days",
        "interval_days": 1,
        "start_at": datetime.fromisoformat("2026-10-24T09:00:00+02:00"),
        "timezone": "Europe/Berlin",
    }
    reminder_id = database_module.create_reminder_in_db(**data)
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminders SET last_handled_scheduled_for_utc = ? WHERE id = ?",
            ("2026-10-25T07:00:00+00:00", reminder_id),
        )
    stale = scheduler_module.build_reminder_read_data(
        database_module.get_reminder_from_db(reminder_id)
    )
    assert database_module.update_reminder_in_db(
        reminder_id=reminder_id, expected_revision=1, **data
    )
    current = scheduler_module.build_reminder_read_data(
        database_module.get_reminder_from_db(reminder_id)
    )
    assert current.revision == 2
    assert current.last_handled_scheduled_for_utc is None
    runtime = AsyncIOScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler_module, "scheduler", runtime)

    assert scheduler_module.reconcile_reminder_job(
        FakeBot(), stale, now=datetime(2026, 10, 25, 7, 15, tzinfo=timezone.utc)
    )
    job = runtime.get_job(str(reminder_id))
    assert job.name == "reminder-revision:2"
    assert job.next_run_time.astimezone(timezone.utc) == datetime(
        2026, 10, 25, 8, tzinfo=timezone.utc
    )


@pytest.fixture
def pending_legacy_case(dst_calendar_case):
    case = dst_calendar_case
    args = dict(case.args)
    spring = case.season == "spring"
    if args["schedule_type"] in {"every_days", "every_week"}:
        days = 1 if args["schedule_type"] == "every_days" else 7
        anchor = datetime.fromisoformat(
            "2026-03-29T09:00:00+01:00" if spring else "2026-10-25T09:00:00+02:00"
        ) - timedelta(days=days)
        args["start_at"] = anchor
        legacy = datetime.fromisoformat(
            "2026-03-29T08:00:00+00:00" if spring else "2026-10-25T07:00:00+00:00"
        )
        canonical = datetime.fromisoformat(
            "2026-03-29T07:00:00+00:00" if spring else "2026-10-25T08:00:00+00:00"
        )
    else:
        legacy = datetime.fromisoformat(
            "2026-03-29T01:30:00+00:00" if spring else "2026-10-25T01:30:00+00:00"
        )
        canonical = case.expected
        if args["schedule_type"] == "once" and not spring:
            args["start_at"] = datetime.fromisoformat("2026-10-25T02:30:00+01:00")
    return SimpleNamespace(
        args=args, fields=case.fields, legacy=legacy, canonical=canonical
    )


def test_legacy_occurrence_identity_is_symmetric(pending_legacy_case) -> None:
    case = pending_legacy_case
    reminder = build_reminder_data(**case.args)

    assert get_equivalent_occurrence_times(reminder, case.canonical) == (case.legacy,)
    assert get_equivalent_occurrence_times(reminder, case.legacy) == (case.canonical,)


@pytest.mark.parametrize(
    "requires_completion", [False, True], ids=["plain", "completion"]
)
def test_restore_and_worker_reuse_legacy_retry_without_early_or_duplicate_send(
    monkeypatch, tmp_path, scheduler_clock, pending_legacy_case, requires_completion
) -> None:
    case = pending_legacy_case
    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(completion_service_module, "datetime", scheduler_clock)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Сохранённая повторная попытка",
        schedule_type=case.args["schedule_type"],
        start_at=case.args["start_at"],
        timezone="Europe/Berlin",
        requires_completion=requires_completion,
        repeat_interval_minutes=60 if requires_completion else None,
        **case.fields,
    )
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminders SET delivery_tracking_started_at_utc = ? WHERE id = ?",
            (
                database_module.format_utc_datetime(case.canonical - timedelta(days=1)),
                reminder_id,
            ),
        )
    attempt_time = max(case.legacy, case.canonical)
    retry_at = attempt_time + timedelta(minutes=5)
    claim_args = {
        "reminder_id": reminder_id,
        "expected_revision": 1,
        "scheduled_for_utc": case.legacy,
        "claim_token": "legacy-claim",
        "now": attempt_time,
        "stale_before": attempt_time - timedelta(minutes=10),
    }
    if requires_completion:
        claim = database_module.claim_completion_occurrence_delivery(
            **claim_args, rendered_text="Сохранённая повторная попытка"
        )
        table = "reminder_completion_occurrences"
        assert database_module.reschedule_completion_occurrence_after_error(
            occurrence_id=claim["occurrence_id"],
            expected_status="pending",
            expected_message_id=None,
            next_attempt_at=retry_at,
            attempts=1,
            last_error="TelegramRetryAfter: synthetic",
        )
        process_worker = completion_service_module.process_due_completion_occurrences
    else:
        claim = database_module.claim_reminder_delivery_occurrence(
            **claim_args, max_attempts=5
        )
        table = "reminder_delivery_occurrences"
        assert database_module.reschedule_reminder_delivery_occurrence(
            occurrence_id=claim["occurrence_id"],
            claim_token="legacy-claim",
            next_attempt_at=retry_at,
            last_error="TelegramRetryAfter: synthetic",
        )
        process_worker = scheduler_module.process_due_reminder_deliveries
    assert claim["outcome"] == "claimed"

    def rows():
        with database_module.get_connection() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    f"SELECT * FROM {table} WHERE reminder_id = ?", (reminder_id,)
                ).fetchall()
            ]

    original = rows()
    runtime = AsyncIOScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler_module, "scheduler", runtime)
    bot = FakeBot()
    scheduler_clock.current = retry_at - timedelta(minutes=3)
    asyncio.run(scheduler_module.restore_active_reminders(bot))
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    asyncio.run(process_worker(bot))
    assert bot.messages == []
    assert rows() == original

    scheduler_clock.current = retry_at + timedelta(seconds=1)
    bot.sent_at = scheduler_clock.current
    asyncio.run(process_worker(bot))
    assert len(bot.messages) == 1
    delivered = rows()
    assert len(delivered) == 1
    assert delivered[0]["id"] == claim["occurrence_id"]
    assert delivered[0]["scheduled_for_utc"] == database_module.format_utc_datetime(
        case.legacy
    )
    assert delivered[0]["status"] == ("active" if requires_completion else "sent")
    assert database_module.get_reminder_from_db(reminder_id)[
        "last_handled_scheduled_for_utc"
    ] == database_module.format_utc_datetime(case.legacy)
    asyncio.run(scheduler_module.restore_active_reminders(bot))
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    asyncio.run(process_worker(bot))
    assert len(bot.messages) == 1


@pytest.mark.parametrize(
    "target", ["2011-12-30T10:00:00+00:00", "2011-12-30T10:30:00+00:00"]
)
def test_whole_day_jump_does_not_alias_distinct_canonical_occurrences(target) -> None:
    reminder = build_reminder_data(
        start_at=datetime.fromisoformat("2011-12-29T00:30:00-10:00"),
        timezone_name="Pacific/Apia",
    )

    # The old key for skipped Dec 30 equals the NEW Dec 31 00:30 key.
    # With no stored generation marker these are deliberately not merged.
    assert (
        get_equivalent_occurrence_times(reminder, datetime.fromisoformat(target)) == ()
    )


def test_get_latest_unhandled_run_at_has_iteration_limit(monkeypatch) -> None:
    monkeypatch.setattr(scheduler_module, "REMINDER_OCCURRENCE_SEARCH_LIMIT", 2)

    with pytest.raises(RuntimeError, match="exceeded the safety limit"):
        scheduler_module.get_latest_unhandled_run_at(
            build_reminder_data(),
            now=datetime(2026, 7, 5, 12, 0, tzinfo=timezone.utc),
        )


def test_format_next_run_line_when_job_not_found(monkeypatch) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    result = format_next_run_line(999)

    assert result == "Следующее напоминание не запланировано"


def test_format_next_run_line_when_job_exists(monkeypatch) -> None:
    fake_scheduler = FakeSchedulerWithJob(FakeJob(datetime(2026, 6, 8, 12, 12)))
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    result = format_next_run_line(1)

    assert result == "Следующее напоминание: 08 июня 2026 года в 12:12"


@pytest.mark.parametrize("text", ["Тест once", "<b>Купить чай & кофе</b>\n2 < 3"])
def test_send_once_reminder_sends_message_and_marks_sent(monkeypatch, text) -> None:
    bot = FakeBot()
    handled = []

    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: handled.append((args, kwargs)) or True,
    )
    scheduled_for = datetime.now(timezone.utc)

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_text=text,
                schedule_type="once",
                interval_days=None,
            ),
            scheduled_for,
            is_catchup=False,
        )
    )

    assert bot.messages == [
        {
            "chat_id": 100,
            "text": f"🔔 {text}",
            "parse_mode": None,
        }
    ]
    assert handled == [
        ((1, scheduled_for), {"final_status": "sent", "sent_at": bot.sent_at})
    ]


def test_send_repeating_reminder_sends_message_and_stays_active(monkeypatch) -> None:
    bot = FakeBot()
    handled = []
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: handled.append((args, kwargs)) or True,
    )
    scheduled_for = datetime.now(timezone.utc)

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_id=2,
                reminder_text="Тест repeating",
            ),
            scheduled_for,
            is_catchup=False,
        )
    )

    assert bot.messages == [
        {
            "chat_id": 100,
            "text": "🔔 Тест repeating",
            "parse_mode": None,
        }
    ]
    assert handled == [
        ((2, scheduled_for), {"final_status": None, "sent_at": bot.sent_at})
    ]


def test_send_repeating_weather_reminder_uses_html_parse_mode(monkeypatch) -> None:
    bot = FakeBot()
    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: None,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda raw_locations: (
            "<b>Прогноз погоды на сегодня</b>\n\n"
            "☁️ <b>Екатеринбург · Свердловская область</b>\n"
            "Сейчас 17°, днём до 26°. Пасмурно.\n"
            "Осадки маловероятны.\n\n"
            "Источник: Open-Meteo"
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: True,
    )

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_id=2,
                reminder_text="Екатеринбург",
                reminder_kind=REMINDER_KIND_WEATHER,
            ),
            datetime.now(timezone.utc),
            is_catchup=False,
        )
    )

    assert bot.messages == [
        {
            "chat_id": 100,
            "text": (
                "<b>Прогноз погоды на сегодня</b>\n\n"
                "☁️ <b>Екатеринбург · Свердловская область</b>\n"
                "Сейчас 17°, днём до 26°. Пасмурно.\n"
                "Осадки маловероятны.\n\n"
                "Источник: Open-Meteo"
            ),
            "parse_mode": "HTML",
        }
    ]


@pytest.mark.parametrize(
    ("delay", "notice_expected"),
    [
        (timedelta(minutes=5), True),
        (timedelta(minutes=4, seconds=59), False),
    ],
)
def test_late_notice_uses_scheduled_time_threshold(
    monkeypatch,
    delay,
    notice_expected,
) -> None:
    fixed_now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    bot = FakeBot()
    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: True,
    )

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(reminder_text="Проверить доставку"),
            fixed_now - delay,
            is_catchup=True,
        )
    )

    [message] = bot.messages
    task = "🔔 Проверить доставку"
    if not notice_expected:
        assert message["text"] == task
        assert "entities" not in message
        return
    notice = "⚠️ Доставлено с опозданием\nПо плану — 11:55 · 18 июля 2026"
    assert message["text"] == f"{task}\n\n{notice}"
    [entity] = message["entities"]
    assert entity.type == "italic"
    assert entity.extract_from(message["text"]) == notice


def test_late_text_keeps_literal_markup_and_uses_local_date(
    monkeypatch, scheduler_clock
) -> None:
    bot = FakeBot()
    scheduler_clock.current = datetime(2026, 7, 22, 19, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(
        scheduler_module, "mark_reminder_occurrence_handled", lambda *a, **kw: True
    )
    text = "🌷 <b>Чай & кофе</b>\n2 < 3"
    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(reminder_text=text, timezone_name="Asia/Yekaterinburg"),
            scheduler_clock.current - timedelta(minutes=8),
            is_catchup=True,
        )
    )
    [message] = bot.messages
    notice = "⚠️ Доставлено с опозданием\nПо плану — 00:02 · 23 июля 2026"
    assert message["text"] == f"🔔 {text}\n\n{notice}"
    assert message["parse_mode"] is None
    [entity] = message["entities"]
    assert entity.type == "italic"
    assert entity.extract_from(message["text"]) == notice


@pytest.mark.parametrize("age", [timedelta(hours=1), timedelta(hours=6)])
def test_fresh_weather_catchup_builds_new_html_report(
    monkeypatch, scheduler_clock, age
) -> None:
    bot = FakeBot()
    build_calls = []
    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: (_ for _ in ()).throw(
            AssertionError("Catch-up must not read a prepared weather report.")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda raw_locations: (
            build_calls.append(raw_locations) or "<b>Новый прогноз</b>"
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: True,
    )

    outcome = asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_kind=REMINDER_KIND_WEATHER,
                reminder_text="Екатеринбург",
            ),
            scheduler_clock.current - age,
            is_catchup=True,
        )
    )

    assert build_calls == ["Екатеринбург"]
    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT
    assert bot.messages[0]["parse_mode"] == "HTML"
    scheduled = scheduler_clock.current - age
    assert bot.messages[0]["text"] == (
        "<b>Новый прогноз</b>\n\n<i>⚠️ Доставлено с опозданием\n"
        f"По плану — {scheduled:%H:%M} · 18 июля 2026</i>"
    )


@pytest.mark.parametrize(
    ("schedule_type", "expected_status"),
    [("every_days", None), ("once", "missed")],
)
def test_stale_weather_catchup_is_handled_without_sending(
    monkeypatch,
    schedule_type,
    expected_status,
) -> None:
    bot = FakeBot()
    handled = []
    scheduled_for = datetime.now(timezone.utc) - timedelta(hours=6, seconds=1)
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: handled.append((args, kwargs)) or True,
    )

    outcome = asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_kind=REMINDER_KIND_WEATHER,
                schedule_type=schedule_type,
                interval_days=None if schedule_type == "once" else 1,
            ),
            scheduled_for,
            is_catchup=True,
        )
    )

    assert outcome == "stale_weather_skipped"
    assert bot.messages == []
    assert handled == [((1, scheduled_for), {"final_status": expected_status})]


def test_sent_occurrence_with_unrecorded_watermark_is_not_resent(
    monkeypatch,
    caplog,
) -> None:
    bot = FakeBot()
    mark_calls = []
    scheduled_for = datetime.now(timezone.utc)

    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: mark_calls.append((args, kwargs)) or False,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_reminder_occurrence_handling_state",
        lambda *args: "missing",
    )

    with caplog.at_level("WARNING"):
        outcome = asyncio.run(
            scheduler_module.deliver_reminder_occurrence(
                bot,
                build_reminder_data(reminder_id=77),
                scheduled_for,
                is_catchup=True,
            )
        )

    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT_UNRECORDED
    assert len(bot.messages) == 1
    assert mark_calls == [
        ((77, scheduled_for), {"final_status": None, "sent_at": bot.sent_at})
    ]
    assert "reminder_id=77" in caplog.text
    assert "database_state=missing" in caplog.text


def test_lost_revision_cas_deletes_stale_sent_message(
    monkeypatch,
) -> None:
    bot = FakeBot()
    scheduled_for = datetime.now(timezone.utc)
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_reminder_occurrence_handling_state",
        lambda *args: "unhandled",
    )

    outcome = asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(reminder_id=77),
            scheduled_for,
            is_catchup=False,
            expected_revision=3,
        )
    )

    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT_UNRECORDED
    assert bot.deleted_messages == [{"chat_id": 100, "message_id": 1}]


def test_stale_message_delete_failure_uses_persistent_queue(monkeypatch) -> None:
    class DeleteFailureBot(FakeBot):
        async def delete_message(self, chat_id: int, message_id: int) -> bool:
            raise TelegramNetworkError(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                message="network unavailable",
            )

    queued = []
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_reminder_occurrence_handling_state",
        lambda *args: "unhandled",
    )
    monkeypatch.setattr(
        scheduler_module,
        "enqueue_reminder_message_deletion",
        lambda **kwargs: queued.append(kwargs) or True,
    )

    bot = DeleteFailureBot()
    before = datetime.now(timezone.utc)
    outcome = asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(reminder_id=77),
            before,
            is_catchup=False,
            expected_revision=3,
        )
    )

    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT_UNRECORDED
    assert len(queued) == 1
    assert queued[0]["reminder_id"] == 77
    assert queued[0]["message_id"] == 1
    assert before <= queued[0]["delete_at"] <= datetime.now(timezone.utc)


def test_revision_change_during_send_cannot_close_new_revision(
    monkeypatch,
    tmp_path,
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Старая ревизия",
        schedule_type="once",
        start_at=datetime(2026, 9, 1, 10, 0),
    )
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_active_reminder_from_db(reminder_id)
    )
    scheduled_for = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)

    class UpdatingBot(FakeBot):
        async def send_message(self, **kwargs):
            message = await super().send_message(**kwargs)
            assert database_module.update_reminder_in_db(
                reminder_id=reminder_id,
                chat_id=100,
                reminder_text="Новая ревизия",
                schedule_type="once",
                start_at=datetime(2026, 9, 2, 10, 0),
                expected_revision=1,
            )
            return message

    bot = UpdatingBot()
    outcome = asyncio.run(
        scheduler_module.deliver_persisted_reminder_occurrence(
            bot,
            reminder,
            scheduled_for,
            is_catchup=False,
        )
    )

    current = database_module.get_active_reminder_from_db(reminder_id)
    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT_UNRECORDED
    assert current is not None
    assert current["revision"] == 2
    assert current["last_handled_scheduled_for_utc"] is None
    assert current["last_sent_at_utc"] is None
    assert bot.deleted_messages == [{"chat_id": 100, "message_id": 1}]
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT status FROM reminder_delivery_occurrences"
        ).fetchone()
    assert occurrence["status"] == "cancelled"


@pytest.mark.parametrize(
    ("delay", "expected_count"),
    [
        (timedelta(minutes=5), 1),
        (timedelta(hours=1), 1),
        (timedelta(hours=2), 0),
        (timedelta(days=1), 1),
    ],
)
def test_hourly_worker_retries_only_current_slot(
    monkeypatch, tmp_path, scheduler_clock, delay, expected_count
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(database_module, "datetime", scheduler_clock)
    monkeypatch.setattr(scheduler_module, "scheduler", FakeScheduler())
    first = scheduler_clock.current
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        interval_hours=1,
        window_start="12:00",
        window_end="13:00",
        start_at=first,
        timezone="UTC",
    )
    bot = FakeBot()
    with monkeypatch.context() as scoped:

        async def fail_first_attempt(**kwargs):
            raise TelegramRetryAfter(
                method=SendMessage(chat_id=100, text="Перерыв"),
                message="Too Many Requests",
                retry_after=120,
            )

        scoped.setattr(bot, "send_message", fail_first_attempt)
        asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    scheduler_clock.current = bot.sent_at = first + delay
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))
    assert len(bot.messages) == expected_count
    with database_module.get_connection() as connection:
        row = connection.execute(
            "SELECT status FROM reminder_delivery_occurrences WHERE scheduled_for_utc = ?",
            (first.isoformat(),),
        ).fetchone()
    assert row["status"] == ("sent" if delay < timedelta(hours=1) else "skipped")
    if expected_count:
        saved = database_module.get_active_reminder_from_db(reminder_id)
        assert (
            saved["last_handled_scheduled_for_utc"]
            == bot.sent_at.replace(minute=0).isoformat()
        )


def test_hourly_weather_does_not_send_if_window_closes_during_preparation(
    monkeypatch, tmp_path, scheduler_clock
):
    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(database_module, "datetime", scheduler_clock)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_kind=REMINDER_KIND_WEATHER,
        reminder_text="Екатеринбург",
        schedule_type="every_hours",
        interval_hours=1,
        window_start="11:00",
        window_end="12:00",
        start_at=scheduler_clock.current,
        timezone="UTC",
    )

    def prepare_report(*args):
        scheduler_clock.current += timedelta(minutes=1)
        return "Прогноз"

    monkeypatch.setattr(scheduler_module, "build_reminder_message", prepare_report)
    bot = FakeBot()
    asyncio.run(scheduler_module.run_scheduled_reminder(bot, reminder_id))
    assert not bot.messages
    with database_module.get_connection() as connection:
        assert (
            connection.execute(
                "SELECT status FROM reminder_delivery_occurrences"
            ).fetchone()["status"]
            == "skipped"
        )


def test_retry_after_is_persisted_and_worker_retries_delivery(
    monkeypatch,
    tmp_path,
) -> None:
    fixed_now = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        current = fixed_now

        @classmethod
        def now(cls, tz=None):
            value = cls.current
            return value if tz is not None else value.replace(tzinfo=None)

    class RetryOnceBot(FakeBot):
        attempts = 0

        async def send_message(self, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                raise TelegramRetryAfter(
                    method=SendMessage(chat_id=kwargs["chat_id"], text=kwargs["text"]),
                    message="Too Many Requests",
                    retry_after=120,
                )
            return await super().send_message(**kwargs)

    use_scheduler_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Повторить после RetryAfter",
        schedule_type="once",
        start_at=fixed_now.replace(tzinfo=None),
    )
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_active_reminder_from_db(reminder_id)
    )
    bot = RetryOnceBot()

    first_outcome = asyncio.run(
        scheduler_module.deliver_persisted_reminder_occurrence(
            bot,
            reminder,
            fixed_now,
            is_catchup=False,
        )
    )
    with database_module.get_connection() as connection:
        pending = connection.execute(
            "SELECT * FROM reminder_delivery_occurrences"
        ).fetchone()

    assert first_outcome == scheduler_module.DELIVERY_OUTCOME_RETRY_SCHEDULED
    assert (
        database_module.get_active_reminder_from_db(reminder_id)["last_sent_at_utc"]
        is None
    )
    assert pending["status"] == "pending"
    assert pending["delivery_attempts"] == 1
    assert datetime.fromisoformat(pending["next_attempt_at_utc"]) == (
        fixed_now + timedelta(seconds=120)
    )

    FrozenDateTime.current = fixed_now + timedelta(seconds=121)
    bot.sent_at = fixed_now + timedelta(seconds=122)
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))

    with database_module.get_connection() as connection:
        delivered = connection.execute(
            "SELECT * FROM reminder_delivery_occurrences"
        ).fetchone()
        stored_reminder = connection.execute(
            "SELECT status, last_sent_at_utc FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()
    assert bot.attempts == 2
    assert delivered["status"] == "sent"
    assert delivered["delivery_attempts"] == 2
    assert stored_reminder["status"] == "sent"
    assert stored_reminder["last_sent_at_utc"] == bot.sent_at.isoformat()


def test_delivery_worker_catches_up_missing_due_completion_job_once(
    monkeypatch,
    tmp_path,
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    scheduled_for = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(
        minutes=1
    )
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Подтвердить выполнение",
        schedule_type="once",
        start_at=scheduled_for.replace(tzinfo=None),
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=60,
    )
    with database_module.get_connection() as connection:
        connection.execute(
            """
            UPDATE reminders
            SET delivery_tracking_started_at_utc = ?
            WHERE id = ?
            """,
            (
                database_module.format_utc_datetime(
                    scheduled_for - timedelta(minutes=1)
                ),
                reminder_id,
            ),
        )

    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    bot = FakeBot()
    bot.sent_at = datetime.now(timezone.utc)

    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))
    asyncio.run(scheduler_module.process_due_reminder_deliveries(bot))

    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            """
            SELECT status
            FROM reminder_completion_occurrences
            WHERE reminder_id = ?
            """,
            (reminder_id,),
        ).fetchone()
        reminder = connection.execute(
            """
            SELECT status, last_handled_scheduled_for_utc
            FROM reminders
            WHERE id = ?
            """,
            (reminder_id,),
        ).fetchone()

    assert len(bot.messages) == 1
    assert occurrence["status"] == "active"
    assert reminder["status"] == "active"
    assert reminder["last_handled_scheduled_for_utc"] == (
        database_module.format_utc_datetime(scheduled_for)
    )


def test_persistent_claim_prevents_parallel_physical_send(
    monkeypatch,
    tmp_path,
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    scheduled_for = datetime.now(timezone.utc)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Не отправлять параллельно",
        schedule_type="every_days",
        start_at=scheduled_for.replace(tzinfo=None),
        interval_days=1,
    )
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_active_reminder_from_db(reminder_id)
    )

    async def run_parallel_delivery():
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingBot(FakeBot):
            async def send_message(self, **kwargs):
                started.set()
                await release.wait()
                return await super().send_message(**kwargs)

        bot = BlockingBot()
        first = asyncio.create_task(
            scheduler_module.deliver_persisted_reminder_occurrence(
                bot,
                reminder,
                scheduled_for,
                is_catchup=False,
            )
        )
        await started.wait()
        second_outcome = await scheduler_module.deliver_persisted_reminder_occurrence(
            bot,
            reminder,
            scheduled_for,
            is_catchup=False,
        )
        release.set()
        first_outcome = await first
        return bot, first_outcome, second_outcome

    bot, first_outcome, second_outcome = asyncio.run(run_parallel_delivery())

    assert first_outcome == scheduler_module.DELIVERY_OUTCOME_SENT
    assert second_outcome == scheduler_module.DELIVERY_OUTCOME_RETRY_SCHEDULED
    assert len(bot.messages) == 1


@pytest.mark.parametrize("reminder_kind", [REMINDER_KIND_TEXT, REMINDER_KIND_WEATHER])
def test_delivery_claim_is_checked_immediately_before_telegram_send(
    monkeypatch,
    tmp_path,
    reminder_kind,
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    scheduled_for = datetime.now(timezone.utc)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Не отправлять после потери claim",
        reminder_kind=reminder_kind,
        schedule_type="every_days",
        start_at=scheduled_for.replace(tzinfo=None),
        interval_days=1,
    )
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_active_reminder_from_db(reminder_id)
    )
    monkeypatch.setattr(
        scheduler_module,
        "refresh_reminder_delivery_claim",
        lambda **kwargs: False,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda raw_locations: "<b>Прогноз</b>",
    )
    bot = FakeBot()

    outcome = asyncio.run(
        scheduler_module.deliver_persisted_reminder_occurrence(
            bot,
            reminder,
            scheduled_for,
            is_catchup=False,
        )
    )

    assert outcome == scheduler_module.DELIVERY_OUTCOME_RETRY_SCHEDULED
    assert bot.messages == []


def test_long_delivery_refreshes_claim_until_pre_send_guard(
    monkeypatch,
    tmp_path,
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    scheduled_for = datetime.now(timezone.utc)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Долгая подготовка",
        schedule_type="every_days",
        start_at=scheduled_for.replace(tzinfo=None),
        interval_days=1,
    )
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_active_reminder_from_db(reminder_id)
    )
    refresh_calls: list[dict[str, object]] = []
    real_refresh = database_module.refresh_reminder_delivery_claim

    async def run_delivery() -> str:
        loop = asyncio.get_running_loop()
        heartbeat_ticks = asyncio.Queue()
        refresh_finished = asyncio.Queue()

        async def wait_for_heartbeat_tick(delay: float) -> None:
            assert delay == scheduler_module.REMINDER_DELIVERY_CLAIM_HEARTBEAT_SECONDS
            await heartbeat_ticks.get()

        def tracking_refresh(**kwargs) -> bool:
            refreshed = real_refresh(**kwargs)
            refresh_calls.append(kwargs)
            loop.call_soon_threadsafe(refresh_finished.put_nowait, refreshed)
            return refreshed

        async def slow_delivery(
            bot,
            received_reminder,
            received_scheduled_for,
            *,
            is_catchup,
            expected_revision,
        ) -> str:
            # Permit each heartbeat explicitly; elapsed wall time is not the oracle.
            for _ in range(2):
                heartbeat_ticks.put_nowait(None)
                assert await asyncio.wait_for(refresh_finished.get(), timeout=5)
            assert len(refresh_calls) == 2
            guard = scheduler_module.CURRENT_DELIVERY_CLAIM_GUARD.get()
            assert guard is not None
            await guard()
            assert await asyncio.wait_for(refresh_finished.get(), timeout=5)
            assert len(refresh_calls) == 3
            return scheduler_module.DELIVERY_OUTCOME_SENT

        monkeypatch.setattr(scheduler_module.asyncio, "sleep", wait_for_heartbeat_tick)
        monkeypatch.setattr(
            scheduler_module, "refresh_reminder_delivery_claim", tracking_refresh
        )
        monkeypatch.setattr(
            scheduler_module, "deliver_reminder_occurrence", slow_delivery
        )
        return await scheduler_module.deliver_persisted_reminder_occurrence(
            FakeBot(),
            reminder,
            scheduled_for,
            is_catchup=False,
        )

    outcome = asyncio.run(run_delivery())

    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT
    assert len(refresh_calls) == 3
    assert len({call["claim_token"] for call in refresh_calls}) == 1


@pytest.mark.parametrize(
    ("claim_age_seconds", "expected_messages"),
    [(119, 0), (120, 1), (121, 1)],
)
def test_delivery_recovers_claim_only_after_two_minutes(
    monkeypatch, tmp_path, scheduler_clock, claim_age_seconds, expected_messages
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    now = scheduler_clock.current
    scheduled_for = now - timedelta(minutes=10)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Восстановить потерянную доставку",
        schedule_type="once",
        start_at=scheduled_for.replace(tzinfo=None),
        timezone="UTC",
    )
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_active_reminder_from_db(reminder_id)
    )
    claimed_at = now - timedelta(seconds=claim_age_seconds)
    initial_claim = database_module.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=reminder.revision,
        scheduled_for_utc=scheduled_for,
        claim_token="previous-worker",
        now=claimed_at,
        stale_before=claimed_at - timedelta(minutes=2),
        max_attempts=10,
    )
    assert initial_claim["outcome"] == "claimed"
    bot = FakeBot()

    outcome = asyncio.run(
        scheduler_module.deliver_persisted_reminder_occurrence(
            bot, reminder, scheduled_for, is_catchup=False
        )
    )

    assert len(bot.messages) == expected_messages
    assert outcome == (
        scheduler_module.DELIVERY_OUTCOME_SENT
        if expected_messages
        else scheduler_module.DELIVERY_OUTCOME_RETRY_SCHEDULED
    )


@pytest.mark.parametrize(
    ("forbidden", "attempts", "should_fail"),
    [(True, 1, True), (False, 9, False), (False, 10, True)],
)
def test_delivery_error_stops_for_terminal_error_or_attempt_limit(
    monkeypatch, scheduler_clock, forbidden, attempts, should_fail
) -> None:
    failed = []
    retried = []
    monkeypatch.setattr(
        scheduler_module,
        "fail_reminder_delivery_occurrence",
        lambda **kwargs: failed.append(kwargs),
    )
    monkeypatch.setattr(
        scheduler_module,
        "reschedule_reminder_delivery_occurrence",
        lambda **kwargs: retried.append(kwargs),
    )
    error = (
        TelegramForbiddenError(
            method=SendMessage(chat_id=100, text="Напоминание"),
            message="bot was blocked",
        )
        if forbidden
        else RuntimeError("temporary failure")
    )

    outcome = asyncio.run(
        scheduler_module.record_reminder_delivery_error(
            occurrence_id=12,
            claim_token="delivery-owner",
            attempts=attempts,
            error=error,
        )
    )

    expected_call = {
        "occurrence_id": 12,
        "claim_token": "delivery-owner",
        "last_error": f"{type(error).__name__}: {error}",
    }
    if should_fail:
        assert outcome == scheduler_module.DELIVERY_OUTCOME_FAILED
        assert failed == [expected_call]
        assert retried == []
    else:
        assert outcome == scheduler_module.DELIVERY_OUTCOME_RETRY_SCHEDULED
        assert failed == []
        assert retried == [
            {
                **expected_call,
                "next_attempt_at": scheduler_clock.current + timedelta(seconds=60),
            }
        ]


def test_database_error_after_send_is_persisted_for_retry(
    monkeypatch,
    tmp_path,
) -> None:
    use_scheduler_test_db(monkeypatch, tmp_path)
    scheduled_for = datetime.now(timezone.utc)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Повторить после ошибки SQLite",
        schedule_type="every_days",
        start_at=scheduled_for.replace(tzinfo=None),
        interval_days=1,
    )
    reminder = scheduler_module.build_reminder_read_data(
        database_module.get_active_reminder_from_db(reminder_id)
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")
        ),
    )
    bot = FakeBot()

    outcome = asyncio.run(
        scheduler_module.deliver_persisted_reminder_occurrence(
            bot,
            reminder,
            scheduled_for,
            is_catchup=False,
        )
    )

    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_delivery_occurrences"
        ).fetchone()
    assert outcome == scheduler_module.DELIVERY_OUTCOME_RETRY_SCHEDULED
    assert len(bot.messages) == 1
    assert occurrence["status"] == "pending"
    assert occurrence["delivery_attempts"] == 1
    assert occurrence["next_attempt_at_utc"] is not None
    assert "database is locked" in occurrence["last_error"]


@pytest.mark.parametrize(
    ("database_state", "expected_outcome"),
    [
        ("already_handled", "stale_weather_skipped"),
        ("missing", "stale_weather_unrecorded"),
    ],
)
def test_stale_weather_skip_requires_recorded_or_newer_watermark(
    monkeypatch,
    database_state,
    expected_outcome,
) -> None:
    scheduled_for = datetime.now(timezone.utc) - timedelta(hours=7)
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_reminder_occurrence_handling_state",
        lambda *args: database_state,
    )

    outcome = asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            FakeBot(),
            build_reminder_data(reminder_kind=REMINDER_KIND_WEATHER),
            scheduled_for,
            is_catchup=True,
        )
    )

    assert outcome == expected_outcome


def test_run_scheduled_reminder_reloads_row_and_skips_handled_occurrence(
    monkeypatch,
) -> None:
    delivered = []
    reminder = build_reminder_data()
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: {"id": reminder_id},
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminder,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_latest_unhandled_run_at",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        lambda *args, **kwargs: delivered.append((args, kwargs)),
    )

    asyncio.run(scheduler_module.run_scheduled_reminder(FakeBot(), reminder.id))

    assert delivered == []


def test_old_scheduled_job_does_nothing_after_reminder_deletion(monkeypatch) -> None:
    delivered = []
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: None,
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        lambda *args, **kwargs: delivered.append((args, kwargs)),
    )

    asyncio.run(scheduler_module.run_scheduled_reminder(FakeBot(), 42))

    assert delivered == []


def test_run_scheduled_reminder_delivers_exact_latest_occurrence(monkeypatch) -> None:
    reminder = build_reminder_data(reminder_id=7)
    scheduled_for = datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc)
    delivered = []

    async def fake_deliver(bot, received_reminder, received_run, *, is_catchup):
        delivered.append((received_reminder.id, received_run, is_catchup))
        return "sent"

    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: {"id": reminder_id},
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminder,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_latest_unhandled_run_at",
        lambda *args, **kwargs: scheduled_for,
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )

    asyncio.run(scheduler_module.run_scheduled_reminder(FakeBot(), reminder.id))

    assert delivered == [(7, scheduled_for, False)]


def test_restore_catches_up_last_runs_and_continues_after_error(
    monkeypatch,
) -> None:
    database_module.init_db()
    fixed_now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    reminders = {
        "first": build_reminder_data(reminder_id=1, reminder_text="Первое"),
        "second": build_reminder_data(reminder_id=2, reminder_text="Второе"),
        "second_updated": build_reminder_data(
            reminder_id=2,
            reminder_text="Второе",
            last_handled_at=datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc),
        ),
        "legacy": build_reminder_data(
            reminder_id=3,
            schedule_type="once",
            start_at=datetime(2026, 6, 1, 10, 0),
            tracking_started_at=datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc),
            interval_days=None,
        ),
        "future": build_reminder_data(
            reminder_id=4,
            schedule_type="once",
            start_at=datetime(2026, 7, 19, 10, 0),
            interval_days=None,
        ),
        "past": build_reminder_data(
            reminder_id=5,
            schedule_type="once",
            start_at=datetime(2026, 7, 18, 11, 0),
            interval_days=None,
        ),
    }
    fake_scheduler = FakeScheduler()
    delivered = []
    missed = []

    async def fake_deliver(bot, reminder, scheduled_for, *, is_catchup):
        delivered.append((reminder.id, scheduled_for, is_catchup))
        if reminder.id == 1:
            raise RuntimeError("first catch-up failed")
        return "sent"

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_reminders",
        lambda: list(reminders),
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminders[row],
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_as_missed",
        lambda reminder_id: missed.append(reminder_id),
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: "second_updated" if reminder_id == 2 else None,
    )

    asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    reminder_jobs = [job for job in fake_scheduler.jobs if job["id"].isdigit()]
    assert {job["id"] for job in reminder_jobs} == {"1", "2", "4"}
    assert all(job["next_run_time"] > fixed_now for job in reminder_jobs)
    regular_jobs = [job for job in reminder_jobs if job["id"] in {"1", "2"}]
    assert {job["next_run_time"] for job in regular_jobs} == {
        datetime(2026, 7, 19, 10, 0, tzinfo=timezone.utc)
    }
    assert missed == [3]
    assert [item[0] for item in delivered] == [1, 2, 5]
    assert delivered[0][1] == datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc)
    assert delivered[1][1] == datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc)
    assert delivered[2][1] == datetime(2026, 7, 18, 11, 0, tzinfo=timezone.utc)
    assert {job["id"] for job in fake_scheduler.jobs} >= {
        "weather-report-prefetch",
        "reminder-message-deletion-cleanup",
    }


def test_restore_waits_for_catchup_before_registering_close_future_run(
    monkeypatch,
) -> None:
    database_module.init_db()

    class MutableDateTime(datetime):
        current = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    reminder_states = {
        "initial": build_reminder_data(
            start_at=datetime(2026, 7, 1, 12, 1),
            last_handled_at=datetime(2026, 7, 16, 12, 1, tzinfo=timezone.utc),
        ),
        "after_july_17": build_reminder_data(
            start_at=datetime(2026, 7, 1, 12, 1),
            last_handled_at=datetime(2026, 7, 17, 12, 1, tzinfo=timezone.utc),
        ),
        "after_july_18": build_reminder_data(
            start_at=datetime(2026, 7, 1, 12, 1),
            last_handled_at=datetime(2026, 7, 18, 12, 1, tzinfo=timezone.utc),
        ),
    }
    fake_scheduler = FakeScheduler()
    first_catchup_started = asyncio.Event()
    allow_first_catchup_to_finish = asyncio.Event()
    second_catchup_started = asyncio.Event()
    allow_second_catchup_to_finish = asyncio.Event()
    delivered = []
    reload_rows = iter(["after_july_17", "after_july_18"])
    reload_calls = []

    async def delayed_deliver(bot, received, scheduled_for, *, is_catchup):
        delivered.append(scheduled_for)
        assert received.id == 1
        assert is_catchup
        assert not any(job["id"].isdigit() for job in fake_scheduler.jobs)
        if len(delivered) == 1:
            first_catchup_started.set()
            await allow_first_catchup_to_finish.wait()
        else:
            second_catchup_started.set()
            await allow_second_catchup_to_finish.wait()
        assert not any(job["id"].isdigit() for job in fake_scheduler.jobs)
        return "sent"

    def fake_reload(reminder_id):
        reload_calls.append(reminder_id)
        return next(reload_rows)

    monkeypatch.setattr(scheduler_module, "datetime", MutableDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_reminders",
        lambda: ["initial"],
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminder_states[row],
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        delayed_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        fake_reload,
    )

    async def run_scenario() -> None:
        restore_task = asyncio.create_task(
            scheduler_module.restore_active_reminders(FakeBot())
        )
        await first_catchup_started.wait()
        assert not any(job["id"].isdigit() for job in fake_scheduler.jobs)
        MutableDateTime.current = datetime(
            2026,
            7,
            18,
            12,
            2,
            tzinfo=timezone.utc,
        )
        allow_first_catchup_to_finish.set()
        await second_catchup_started.wait()
        assert not any(job["id"].isdigit() for job in fake_scheduler.jobs)
        allow_second_catchup_to_finish.set()
        await restore_task

    asyncio.run(run_scenario())

    assert delivered == [
        datetime(2026, 7, 17, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 7, 18, 12, 1, tzinfo=timezone.utc),
    ]
    assert reload_calls == [1, 1]
    reminder_jobs = [job for job in fake_scheduler.jobs if job["id"].isdigit()]
    assert len(reminder_jobs) == 1
    assert reminder_jobs[0]["next_run_time"] == datetime(
        2026,
        7,
        19,
        12,
        1,
        tzinfo=timezone.utc,
    )


def test_restore_reloads_regular_reminder_after_recorded_catchup(
    monkeypatch,
) -> None:
    database_module.init_db()
    fixed_now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    reminders = {
        "initial": build_reminder_data(
            last_handled_at=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
        ),
        "updated": build_reminder_data(
            last_handled_at=datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc),
        ),
    }
    fake_scheduler = FakeScheduler()
    reload_calls = []
    delivered = []

    async def fake_deliver(bot, reminder, scheduled_for, *, is_catchup):
        delivered.append(scheduled_for)
        return scheduler_module.DELIVERY_OUTCOME_SENT

    def fake_reload(reminder_id):
        reload_calls.append(reminder_id)
        return "updated"

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_reminders",
        lambda: ["initial"],
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminders[row],
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        fake_reload,
    )

    asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    assert delivered == [datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc)]
    assert reload_calls == [1]
    reminder_jobs = [job for job in fake_scheduler.jobs if job["id"] == "1"]
    assert reminder_jobs[0]["next_run_time"] == datetime(
        2026,
        7,
        19,
        10,
        0,
        tzinfo=timezone.utc,
    )


def test_restore_does_not_schedule_regular_reminder_that_became_inactive(
    monkeypatch,
) -> None:
    fixed_now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    reminder = build_reminder_data(
        last_handled_at=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
    )
    fake_scheduler = FakeScheduler()
    delivered = []
    reload_calls = []

    async def fake_deliver(bot, received, scheduled_for, *, is_catchup):
        delivered.append(scheduled_for)
        return scheduler_module.DELIVERY_OUTCOME_SENT

    def fake_reload(reminder_id):
        reload_calls.append(reminder_id)
        return None

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "get_all_active_reminders", lambda: [1])
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminder,
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        fake_reload,
    )

    asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    assert delivered == [datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc)]
    assert reload_calls == [1]
    assert not any(job["id"].isdigit() for job in fake_scheduler.jobs)


@pytest.mark.parametrize("current_hour", [10, 12])
def test_restore_sent_unrecorded_does_not_repeat_catchup(
    monkeypatch,
    current_hour,
) -> None:
    database_module.init_db()
    fixed_now = datetime(2026, 7, 18, current_hour, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    reminder = build_reminder_data(
        last_handled_at=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
    )
    fake_scheduler = FakeScheduler()
    delivered = []

    async def fake_deliver(bot, received, scheduled_for, *, is_catchup):
        delivered.append(scheduled_for)
        return scheduler_module.DELIVERY_OUTCOME_SENT_UNRECORDED

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "get_all_active_reminders", lambda: [1])
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminder,
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: (_ for _ in ()).throw(
            AssertionError("Unrecorded catch-up must not reload for redelivery.")
        ),
    )

    asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    assert delivered == [datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc)]
    reminder_jobs = [job for job in fake_scheduler.jobs if job["id"] == "1"]
    assert reminder_jobs[0]["next_run_time"] == datetime(
        2026,
        7,
        19,
        10,
        0,
        tzinfo=timezone.utc,
    )


def test_restore_catchup_limit_stops_pathological_cycle(
    monkeypatch,
    caplog,
) -> None:
    fixed_now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    reminder = build_reminder_data()
    fake_scheduler = FakeScheduler()
    delivered = []
    calculation_calls = []

    def pathological_calculation(received, *, now):
        calculation_calls.append(received.id)
        return fixed_now - timedelta(minutes=len(calculation_calls))

    async def fake_deliver(bot, received, scheduled_for, *, is_catchup):
        delivered.append(scheduled_for)
        return scheduler_module.DELIVERY_OUTCOME_SENT

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "REMINDER_RESTORE_CATCHUP_LIMIT", 2)
    monkeypatch.setattr(scheduler_module, "get_all_active_reminders", lambda: [1])
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminder,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_latest_unhandled_run_at",
        pathological_calculation,
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: 1,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    assert len(delivered) == 2
    assert calculation_calls == [1, 1, 1]
    assert "stage=catchup_limit limit=2" in caplog.text
    assert not any(job["id"].isdigit() for job in fake_scheduler.jobs)


def test_restore_catches_iteration_created_during_repeated_catchup(
    monkeypatch,
) -> None:
    database_module.init_db()

    class MutableDateTime(datetime):
        current = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    reminder_states = {
        day: build_reminder_data(
            start_at=datetime(2026, 7, 1, 12, 1),
            last_handled_at=datetime(2026, 7, day, 12, 1, tzinfo=timezone.utc),
        )
        for day in (16, 17, 18, 19)
    }
    fake_scheduler = FakeScheduler()
    delivered = []
    reload_days = iter((17, 18, 19))

    async def fake_deliver(bot, reminder, scheduled_for, *, is_catchup):
        delivered.append(scheduled_for)
        if len(delivered) == 1:
            MutableDateTime.current = datetime(
                2026,
                7,
                18,
                12,
                2,
                tzinfo=timezone.utc,
            )
        elif len(delivered) == 2:
            MutableDateTime.current = datetime(
                2026,
                7,
                19,
                12,
                2,
                tzinfo=timezone.utc,
            )
        return scheduler_module.DELIVERY_OUTCOME_SENT

    monkeypatch.setattr(scheduler_module, "datetime", MutableDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "get_all_active_reminders", lambda: [16])
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda day: reminder_states[day],
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: next(reload_days),
    )

    asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    assert delivered == [
        datetime(2026, 7, 17, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 7, 18, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 7, 19, 12, 1, tzinfo=timezone.utc),
    ]
    reminder_jobs = [job for job in fake_scheduler.jobs if job["id"] == "1"]
    assert reminder_jobs[0]["next_run_time"] == datetime(
        2026,
        7,
        20,
        12,
        1,
        tzinfo=timezone.utc,
    )


def test_restore_mapping_error_does_not_block_next_or_maintenance_jobs(
    monkeypatch,
    caplog,
) -> None:
    database_module.init_db()
    fixed_now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    future = build_reminder_data(
        reminder_id=2,
        chat_id=202,
        schedule_type="once",
        start_at=datetime(2026, 7, 19, 10, 0),
        interval_days=None,
    )
    rows = [
        {"id": 1, "chat_id": 101},
        {"id": 2, "chat_id": 202},
    ]
    fake_scheduler = FakeScheduler()

    def fake_build(row):
        if row["id"] == 1:
            raise ValueError("invalid reminder row")
        return future

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "get_all_active_reminders", lambda: rows)
    monkeypatch.setattr(scheduler_module, "build_reminder_read_data", fake_build)

    with caplog.at_level("ERROR"):
        asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    job_ids = {job["id"] for job in fake_scheduler.jobs}
    assert job_ids >= {
        "2",
        "weather-report-prefetch",
        "reminder-message-deletion-cleanup",
    }
    assert "reminder_id=1 chat_id=101 stage=mapping error_type=ValueError" in (
        caplog.text
    )


def test_restore_calculation_error_does_not_block_next_reminder(
    monkeypatch,
    caplog,
) -> None:
    database_module.init_db()
    fixed_now = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    reminders = {
        1: build_reminder_data(reminder_id=1, chat_id=101),
        2: build_reminder_data(
            reminder_id=2,
            chat_id=202,
            schedule_type="once",
            start_at=datetime(2026, 7, 19, 10, 0),
            interval_days=None,
        ),
    }
    fake_scheduler = FakeScheduler()
    real_calculation = scheduler_module.get_latest_unhandled_run_at

    def fake_calculation(reminder, *, now):
        if reminder.id == 1:
            raise RuntimeError("invalid trigger")
        return real_calculation(reminder, now=now)

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_reminders",
        lambda: [
            {"id": 1, "chat_id": 101},
            {"id": 2, "chat_id": 202},
        ],
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminders[row["id"]],
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_latest_unhandled_run_at",
        fake_calculation,
    )

    with caplog.at_level("ERROR"):
        asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    assert {job["id"] for job in fake_scheduler.jobs} >= {
        "2",
        "weather-report-prefetch",
        "reminder-message-deletion-cleanup",
    }
    assert (
        "reminder_id=1 chat_id=101 stage=catchup_calculation error_type=RuntimeError"
    ) in caplog.text


def test_future_once_becomes_catchup_while_previous_reminder_is_processed(
    monkeypatch,
) -> None:
    class MutableDateTime(datetime):
        current = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    repeating = build_reminder_data(
        reminder_id=1,
        start_at=datetime(2026, 7, 1, 10, 0),
        last_handled_at=datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc),
    )
    repeating_updated = build_reminder_data(
        reminder_id=1,
        start_at=datetime(2026, 7, 1, 10, 0),
        last_handled_at=datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc),
    )
    once = build_reminder_data(
        reminder_id=2,
        schedule_type="once",
        start_at=datetime(2026, 7, 18, 12, 0, 30),
        interval_days=None,
    )
    reminders = {1: repeating, 2: once}
    fake_scheduler = FakeScheduler()
    delivered = []

    async def fake_deliver(bot, reminder, scheduled_for, *, is_catchup):
        delivered.append((reminder.id, scheduled_for, is_catchup))
        if reminder.id == 1:
            MutableDateTime.current = datetime(
                2026,
                7,
                18,
                12,
                1,
                tzinfo=timezone.utc,
            )
        return "sent"

    monkeypatch.setattr(scheduler_module, "datetime", MutableDateTime)
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_reminders",
        lambda: [
            {"id": 1, "chat_id": 100},
            {"id": 2, "chat_id": 100},
        ],
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda row: reminders[row["id"]],
    )
    monkeypatch.setattr(
        scheduler_module,
        "deliver_persisted_reminder_occurrence",
        fake_deliver,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_active_reminder_from_db",
        lambda reminder_id: (
            {"id": 1, "chat_id": 100, "reloaded": True} if reminder_id == 1 else None
        ),
    )

    def map_initial_or_reloaded(row):
        if row.get("reloaded"):
            return repeating_updated
        return reminders[row["id"]]

    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        map_initial_or_reloaded,
    )

    asyncio.run(scheduler_module.restore_active_reminders(FakeBot()))

    assert [item[0] for item in delivered] == [1, 2]
    assert delivered[1][1] == datetime(
        2026,
        7,
        18,
        12,
        0,
        30,
        tzinfo=timezone.utc,
    )
    assert not any(job["id"] == "2" for job in fake_scheduler.jobs)


def test_build_reminder_message_returns_text_for_text_reminder() -> None:
    assert (
        build_reminder_message(
            reminder_text="Тест text",
            reminder_kind=REMINDER_KIND_TEXT,
        )
        == "Тест text"
    )


def test_build_reminder_message_builds_weather_report(monkeypatch) -> None:
    calls = []

    def fake_build_weather_report(raw_locations: str) -> str:
        calls.append(raw_locations)
        return "<b>Прогноз погоды на сегодня</b>\n\n☁️ <b>Екатеринбург</b>"

    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        fake_build_weather_report,
    )

    assert (
        build_reminder_message(
            reminder_text="Екатеринбург",
            reminder_kind=REMINDER_KIND_WEATHER,
        )
        == "<b>Прогноз погоды на сегодня</b>\n\n☁️ <b>Екатеринбург</b>"
    )
    assert calls == ["Екатеринбург"]


def test_build_reminder_message_returns_readable_weather_validation_error(
    monkeypatch,
) -> None:
    def fake_build_weather_report(raw_locations: str) -> str:
        raise ValueError("weather_locations are required.")

    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        fake_build_weather_report,
    )

    assert (
        build_reminder_message(
            reminder_text="",
            reminder_kind=REMINDER_KIND_WEATHER,
        )
        == "Не удалось подготовить прогноз погоды.\n"
        "weather_locations are required."
    )


def test_build_reminder_message_returns_readable_weather_service_error(
    monkeypatch,
) -> None:
    def fake_build_weather_report(raw_locations: str) -> str:
        raise scheduler_module.WeatherServiceError(
            "Погодный сервис временно недоступен."
        )

    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        fake_build_weather_report,
    )

    assert (
        build_reminder_message(
            reminder_text="Екатеринбург",
            reminder_kind=REMINDER_KIND_WEATHER,
        )
        == "Не удалось получить прогноз погоды.\n"
        "Погодный сервис временно недоступен."
    )


def test_build_reminder_message_propagates_retryable_weather_failure(
    monkeypatch,
) -> None:
    retryable_error = scheduler_module.WeatherServiceError(
        "Погодный сервис временно недоступен.",
        retryable=True,
        retry_after_seconds=17,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda raw_locations: (_ for _ in ()).throw(retryable_error),
    )

    with pytest.raises(scheduler_module.WeatherServiceError) as captured:
        build_reminder_message(
            reminder_text="Екатеринбург",
            reminder_kind=REMINDER_KIND_WEATHER,
        )

    assert captured.value is retryable_error
    assert scheduler_module.get_reminder_delivery_retry_delay(
        captured.value
    ) == timedelta(seconds=17)


def test_schedule_monthly_day_reminder_registers_selected_day(monkeypatch) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    start_at = datetime(2026, 6, 11, 12, 12)

    schedule_reminder(
        bot=FakeBot(),
        reminder_id=7,
        schedule_type="monthly_day",
        start_at=start_at,
        month_day=11,
    )

    job = fake_scheduler.jobs[0]

    local_timezone = ZoneInfo("Asia/Yekaterinburg")
    expected = start_at.replace(tzinfo=local_timezone)
    assert job["trigger"].get_next_fire_time(None, expected) == expected
    assert job["trigger"].get_next_fire_time(expected, expected) == datetime(
        2026, 7, 11, 12, 12, tzinfo=local_timezone
    )
    assert job["id"] == "7"


def test_schedule_last_month_day_reminder_registers_calendar_month_end(monkeypatch):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    start_at = datetime(2026, 2, 28, 12, 12)

    schedule_reminder(
        bot=FakeBot(),
        reminder_id=7,
        schedule_type="monthly_day",
        start_at=start_at,
        month_day=0,
    )

    job = fake_scheduler.jobs[0]

    local_timezone = ZoneInfo("Asia/Yekaterinburg")
    expected = start_at.replace(tzinfo=local_timezone)
    assert job["trigger"].get_next_fire_time(None, expected) == expected
    assert job["trigger"].get_next_fire_time(expected, expected) == datetime(
        2026, 3, 31, 12, 12, tzinfo=local_timezone
    )


def test_schedule_healthcheck_adds_one_time_startup_job(monkeypatch) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    bot = FakeBot()

    schedule_healthcheck(
        bot=bot,
        chat_id=100,
    )

    assert len(fake_scheduler.jobs) == 1

    job = fake_scheduler.jobs[0]

    assert job["func"] == send_healthcheck
    assert job["trigger"] == "date"
    assert isinstance(job["run_date"], datetime)
    assert job["args"] == [bot, 100]
    assert job["id"] == "healthcheck"
    assert job["replace_existing"] is True
    assert "minutes" not in job
    assert "next_run_time" not in job


def test_send_healthcheck_sends_status_message(monkeypatch) -> None:
    class FakeHealthScheduler:
        running = True

        def get_jobs(self):
            return [object(), object(), object()]

    bot = FakeBot()

    monkeypatch.setattr(scheduler_module, "scheduler", FakeHealthScheduler())
    monkeypatch.setattr(
        scheduler_module,
        "fetch_active_reminders",
        lambda: [object(), object()],
    )
    monkeypatch.setattr(scheduler_module, "count_active_chats", lambda: 1)

    asyncio.run(
        send_healthcheck(
            bot=bot,
            chat_id=100,
        )
    )

    assert len(bot.messages) == 1

    message = bot.messages[0]

    assert message["chat_id"] == 100
    assert "✅ Бот работает." in message["text"]
    assert "Время сервера UTC:" in message["text"]
    assert "Scheduler: running" in message["text"]
    assert "Запланированных jobs: 3" in message["text"]
    assert "Активных напоминаний в базе: 2" in message["text"]
    assert "Чатов с активными напоминаниями: 1" in message["text"]


def test_schedule_weather_report_prefetch_adds_minutely_job(monkeypatch) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    scheduler_module.schedule_weather_report_prefetch()

    assert len(fake_scheduler.jobs) == 1

    job = fake_scheduler.jobs[0]

    assert job["func"] == scheduler_module.prefetch_weather_reports
    assert job["trigger"] == "interval"
    assert job["minutes"] == 1
    assert job["id"] == "weather-report-prefetch"
    assert job["replace_existing"] is True
    assert job["max_instances"] == 1
    assert job["coalesce"] is True
    assert "next_run_time" in job


@pytest.mark.parametrize(
    (
        "minutes_until_due",
        "cached",
        "build_minutes",
        "expected_builds",
        "expected_saves",
    ),
    [
        pytest.param(4, False, 0, 1, 1, id="upcoming"),
        pytest.param(5, False, 0, 1, 1, id="window-boundary"),
        pytest.param(6, False, 0, 0, 0, id="outside-window"),
        pytest.param(4, True, 0, 0, 0, id="already-prepared"),
        pytest.param(4, False, 4, 1, 0, id="finished-at-due-time"),
        pytest.param(4, False, 5, 1, 0, id="finished-after-due-time"),
    ],
)
def test_prefetch_weather_reports_saves_report_for_upcoming_reminder(
    monkeypatch,
    scheduler_clock,
    expired_location_cache_calls,
    minutes_until_due,
    cached,
    build_minutes,
    expected_builds,
    expected_saves,
) -> None:
    now = scheduler_clock.current
    scheduled_for = now + timedelta(minutes=minutes_until_due)
    reminder_data = SimpleNamespace(
        id=12,
        revision=4,
        reminder_kind=REMINDER_KIND_WEATHER,
        reminder_text="Екатеринбург; Хургада",
    )
    build_calls = []
    saved_reports = []

    monkeypatch.setattr(
        scheduler_module,
        "delete_expired_prepared_weather_reports",
        lambda now: None,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_weather_reminders",
        lambda: [object()],
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_reminders",
        lambda: (_ for _ in ()).throw(
            AssertionError("Weather prefetch must use the filtered database query.")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda reminder: reminder_data,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_next_run_at",
        lambda reminder_id: scheduled_for,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: {"report_html": "Уже подготовленный прогноз"} if cached else None,
    )

    def fake_build_weather_report(
        raw_locations: str,
        *,
        target_time_utc: datetime,
        raise_on_error: bool,
        request_attempts: int,
    ) -> str:
        build_calls.append(
            {
                "raw_locations": raw_locations,
                "target_time_utc": target_time_utc,
                "raise_on_error": raise_on_error,
                "request_attempts": request_attempts,
            }
        )
        scheduler_clock.current += timedelta(minutes=build_minutes)
        return "Подготовленный прогноз"

    def fake_save_prepared_weather_report(
        reminder_id: int,
        reminder_revision: int,
        report_scheduled_for: datetime,
        reminder_text: str,
        report_html: str,
    ) -> bool:
        saved_reports.append(
            {
                "reminder_id": reminder_id,
                "reminder_revision": reminder_revision,
                "scheduled_for": report_scheduled_for,
                "reminder_text": reminder_text,
                "report_html": report_html,
            }
        )
        return True

    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        fake_build_weather_report,
    )
    monkeypatch.setattr(
        scheduler_module,
        "save_prepared_weather_report",
        fake_save_prepared_weather_report,
    )

    asyncio.run(scheduler_module.prefetch_weather_reports())

    assert expired_location_cache_calls == [
        {"expired_before": now - timedelta(days=30), "limit": 1000}
    ]
    assert (
        build_calls
        == [
            {
                "raw_locations": "Екатеринбург; Хургада",
                "target_time_utc": scheduled_for,
                "raise_on_error": True,
                "request_attempts": 1,
            }
        ][:expected_builds]
    )
    assert (
        saved_reports
        == [
            {
                "reminder_id": 12,
                "reminder_revision": 4,
                "scheduled_for": scheduled_for,
                "reminder_text": "Екатеринбург; Хургада",
                "report_html": "Подготовленный прогноз",
            }
        ][:expected_saves]
    )


def test_prefetch_weather_reports_does_not_save_failed_report(
    monkeypatch, scheduler_clock, expired_location_cache_calls
) -> None:
    scheduled_for = scheduler_clock.current + timedelta(minutes=4)
    reminder_data = SimpleNamespace(
        id=12,
        revision=4,
        reminder_kind=REMINDER_KIND_WEATHER,
        reminder_text="Екатеринбург",
    )
    saved_reports = []

    monkeypatch.setattr(
        scheduler_module,
        "delete_expired_prepared_weather_reports",
        lambda now: None,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_weather_reminders",
        lambda: [object()],
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda reminder: reminder_data,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_next_run_at",
        lambda reminder_id: scheduled_for,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: None,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            scheduler_module.WeatherServiceError("Погодный сервис временно недоступен.")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "save_prepared_weather_report",
        lambda *args: saved_reports.append(args),
    )

    asyncio.run(scheduler_module.prefetch_weather_reports())

    assert saved_reports == []
    assert expired_location_cache_calls == [
        {"expired_before": scheduler_clock.current - timedelta(days=30), "limit": 1000}
    ]


def test_prefetch_weather_reports_continues_when_cache_is_unavailable(
    monkeypatch,
    caplog,
    scheduler_clock,
    expired_location_cache_calls,
) -> None:
    scheduled_for = scheduler_clock.current + timedelta(minutes=4)
    reminder_data = SimpleNamespace(
        id=12,
        revision=4,
        reminder_kind=REMINDER_KIND_WEATHER,
        reminder_text="Екатеринбург",
    )
    build_calls = []

    monkeypatch.setattr(
        scheduler_module,
        "delete_expired_prepared_weather_reports",
        lambda now: (_ for _ in ()).throw(
            sqlite3.OperationalError("cache unavailable")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_all_active_weather_reminders",
        lambda: [object()],
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_read_data",
        lambda reminder: reminder_data,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_next_run_at",
        lambda reminder_id: scheduled_for,
    )
    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: (_ for _ in ()).throw(
            sqlite3.OperationalError("cache unavailable")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda *args, **kwargs: build_calls.append((args, kwargs)) or "report",
    )
    monkeypatch.setattr(
        scheduler_module,
        "save_prepared_weather_report",
        lambda *args: (_ for _ in ()).throw(
            sqlite3.OperationalError("cache unavailable")
        ),
    )

    with caplog.at_level("ERROR"):
        asyncio.run(scheduler_module.prefetch_weather_reports())

    assert len(build_calls) == 1
    assert expired_location_cache_calls == [
        {"expired_before": scheduler_clock.current - timedelta(days=30), "limit": 1000}
    ]
    assert "Could not delete expired prepared weather reports" in caplog.text
    assert "Prepared weather report cache lookup failed" in caplog.text
    assert "Prepared weather report cache write failed" in caplog.text


def test_send_repeating_weather_reminder_uses_prepared_report_and_deletes_it(
    monkeypatch,
) -> None:
    bot = FakeBot()
    deleted_reports = []
    prepared_report = {
        "scheduled_for_utc": "2026-07-07T04:30:00+00:00",
        "report_html": "<b>Подготовленный прогноз</b>",
    }

    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: prepared_report,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_reminder_message",
        lambda *args: (_ for _ in ()).throw(
            AssertionError(
                "Не должен выполняться новый запрос погоды при готовом отчёте."
            )
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "delete_prepared_weather_report",
        lambda reminder_id, reminder_revision, scheduled_for_utc: (
            deleted_reports.append(
                {
                    "reminder_id": reminder_id,
                    "reminder_revision": reminder_revision,
                    "scheduled_for_utc": scheduled_for_utc,
                }
            )
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: True,
    )

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_id=12,
                reminder_text="Екатеринбург",
                reminder_kind=REMINDER_KIND_WEATHER,
            ),
            datetime.now(timezone.utc),
            is_catchup=False,
        )
    )

    assert bot.messages == [
        {
            "chat_id": 100,
            "text": "<b>Подготовленный прогноз</b>",
            "parse_mode": "HTML",
        }
    ]
    assert deleted_reports == [
        {
            "reminder_id": 12,
            "reminder_revision": 1,
            "scheduled_for_utc": "2026-07-07T04:30:00+00:00",
        }
    ]


def test_weather_delivery_records_success_when_prepared_cache_delete_fails(
    monkeypatch,
    caplog,
) -> None:
    bot = FakeBot()
    scheduled_for = datetime.now(timezone.utc)
    handled = []
    prepared_report = {
        "scheduled_for_utc": "2026-07-07T04:30:00+00:00",
        "report_html": "<b>Подготовленный прогноз</b>",
    }

    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: prepared_report,
    )
    monkeypatch.setattr(
        scheduler_module,
        "delete_prepared_weather_report",
        lambda *args: (_ for _ in ()).throw(
            sqlite3.OperationalError("cache unavailable")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: handled.append((args, kwargs)) or True,
    )

    with caplog.at_level("ERROR"):
        outcome = asyncio.run(
            scheduler_module.deliver_reminder_occurrence(
                bot,
                build_reminder_data(
                    reminder_id=12,
                    reminder_text="Екатеринбург",
                    reminder_kind=REMINDER_KIND_WEATHER,
                ),
                scheduled_for,
                is_catchup=False,
            )
        )

    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT
    assert len(bot.messages) == 1
    assert handled == [
        ((12, scheduled_for), {"final_status": None, "sent_at": bot.sent_at})
    ]
    assert "Prepared weather report cache deletion failed" in caplog.text


def test_weather_delivery_falls_back_when_prepared_cache_lookup_fails(
    monkeypatch,
    caplog,
) -> None:
    bot = FakeBot()
    scheduled_for = datetime.now(timezone.utc)
    handled = []
    build_calls = []

    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: (_ for _ in ()).throw(
            sqlite3.OperationalError("cache unavailable")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda raw_locations: (
            build_calls.append(raw_locations) or "<b>Новый прогноз</b>"
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: handled.append((args, kwargs)) or True,
    )

    with caplog.at_level("ERROR"):
        outcome = asyncio.run(
            scheduler_module.deliver_reminder_occurrence(
                bot,
                build_reminder_data(
                    reminder_id=12,
                    reminder_text="Екатеринбург",
                    reminder_kind=REMINDER_KIND_WEATHER,
                ),
                scheduled_for,
                is_catchup=False,
            )
        )

    assert outcome == scheduler_module.DELIVERY_OUTCOME_SENT
    assert build_calls == ["Екатеринбург"]
    assert len(bot.messages) == 1
    assert handled == [
        ((12, scheduled_for), {"final_status": None, "sent_at": bot.sent_at})
    ]
    assert "Prepared weather report cache lookup failed" in caplog.text


def test_successful_send_with_auto_delete_enqueues_message(monkeypatch) -> None:
    bot = FakeBot()
    queued_messages = []

    def fake_enqueue_reminder_message_deletion(**kwargs) -> bool:
        queued_messages.append(kwargs)
        return True

    monkeypatch.setattr(
        scheduler_module,
        "enqueue_reminder_message_deletion",
        fake_enqueue_reminder_message_deletion,
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: True,
    )

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_id=2,
                reminder_text="Тест repeating",
                delete_after_two_days=True,
            ),
            datetime.now(timezone.utc),
            is_catchup=True,
        )
    )

    assert len(bot.messages) == 1
    assert queued_messages == [
        {
            "reminder_id": 2,
            "chat_id": 100,
            "message_id": 1,
            "sent_at": bot.sent_at,
            "delete_at": bot.sent_at + timedelta(hours=47, minutes=45),
        }
    ]


def test_successful_send_without_auto_delete_does_not_enqueue(monkeypatch) -> None:
    bot = FakeBot()

    monkeypatch.setattr(
        scheduler_module,
        "enqueue_reminder_message_deletion",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("Disabled auto-delete must not enqueue a message.")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: True,
    )

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_id=2,
                reminder_text="Тест repeating",
            ),
            datetime.now(timezone.utc),
            is_catchup=False,
        )
    )

    assert len(bot.messages) == 1


def test_send_error_does_not_enqueue_message(monkeypatch) -> None:
    class FailingBot(FakeBot):
        async def send_message(self, **kwargs):
            raise RuntimeError("Telegram send failed")

    queued_messages = []
    handled = []
    monkeypatch.setattr(
        scheduler_module,
        "enqueue_reminder_message_deletion",
        lambda **kwargs: queued_messages.append(kwargs),
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: handled.append((args, kwargs)) or True,
    )

    with pytest.raises(RuntimeError, match="Telegram send failed"):
        asyncio.run(
            scheduler_module.deliver_reminder_occurrence(
                FailingBot(),
                build_reminder_data(
                    reminder_id=2,
                    reminder_text="Тест repeating",
                    delete_after_two_days=True,
                ),
                datetime.now(timezone.utc),
                is_catchup=False,
            )
        )

    assert queued_messages == []
    assert handled == []


def test_queue_write_error_does_not_resend_or_block_once_status(
    monkeypatch,
) -> None:
    bot = FakeBot()
    enqueue_attempts = []
    handled = []

    def fail_enqueue(**kwargs) -> bool:
        enqueue_attempts.append(kwargs)
        raise sqlite3.OperationalError("database is locked")

    async def skip_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(
        scheduler_module,
        "enqueue_reminder_message_deletion",
        fail_enqueue,
    )
    monkeypatch.setattr(scheduler_module.asyncio, "sleep", skip_sleep)
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: handled.append((args, kwargs)) or True,
    )
    scheduled_for = datetime.now(timezone.utc)

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_text="Тест once",
                schedule_type="once",
                interval_days=None,
                delete_after_two_days=True,
            ),
            scheduled_for,
            is_catchup=False,
        )
    )

    assert len(bot.messages) == 1
    assert len(enqueue_attempts) == scheduler_module.MESSAGE_DELETION_ENQUEUE_ATTEMPTS
    assert handled == [
        ((1, scheduled_for), {"final_status": "sent", "sent_at": bot.sent_at})
    ]


def test_weather_error_message_is_enqueued_when_telegram_accepts_it(
    monkeypatch,
) -> None:
    bot = FakeBot()
    queued_messages = []
    monkeypatch.setattr(
        scheduler_module,
        "get_prepared_weather_report",
        lambda *args: None,
    )
    monkeypatch.setattr(
        scheduler_module,
        "build_weather_report",
        lambda raw_locations: (_ for _ in ()).throw(
            scheduler_module.WeatherServiceError("Сервис временно недоступен.")
        ),
    )
    monkeypatch.setattr(
        scheduler_module,
        "enqueue_reminder_message_deletion",
        lambda **kwargs: queued_messages.append(kwargs) or True,
    )
    monkeypatch.setattr(
        scheduler_module,
        "mark_reminder_occurrence_handled",
        lambda *args, **kwargs: True,
    )

    asyncio.run(
        scheduler_module.deliver_reminder_occurrence(
            bot,
            build_reminder_data(
                reminder_id=12,
                reminder_text="Екатеринбург",
                reminder_kind=REMINDER_KIND_WEATHER,
                delete_after_two_days=True,
            ),
            datetime.now(timezone.utc),
            is_catchup=False,
        )
    )

    assert "Не удалось получить прогноз погоды" in bot.messages[0]["text"]
    assert queued_messages[0]["message_id"] == 1


def build_message_deletion_row(
    *,
    queue_id: int = 1,
    message_id: int = 501,
    sent_at: datetime,
    delete_at: datetime | None = None,
    delete_attempts: int = 0,
) -> dict[str, object]:
    actual_delete_at = delete_at or (sent_at + scheduler_module.MESSAGE_DELETION_DELAY)
    return {
        "id": queue_id,
        "reminder_id": 12,
        "chat_id": 100,
        "message_id": message_id,
        "sent_at_utc": sent_at.isoformat(timespec="seconds"),
        "delete_at_utc": actual_delete_at.isoformat(timespec="seconds"),
        "delete_attempts": delete_attempts,
        "next_attempt_at_utc": actual_delete_at.isoformat(timespec="seconds"),
        "last_error": None,
    }


def test_message_is_not_deleted_before_delete_at(monkeypatch) -> None:
    bot = FakeBot()
    now = datetime.now(timezone.utc)
    row = build_message_deletion_row(sent_at=now - timedelta(hours=1))
    rescheduled = []
    monkeypatch.setattr(
        scheduler_module,
        "reschedule_reminder_message_deletion",
        lambda **kwargs: rescheduled.append(kwargs),
    )

    asyncio.run(scheduler_module.process_reminder_message_deletion(bot, row))

    assert bot.deleted_messages == []
    assert rescheduled[0]["next_attempt_at"] == scheduler_module.parse_utc_datetime(
        row["delete_at_utc"]
    )


def test_message_is_deleted_at_delete_at(monkeypatch, scheduler_clock) -> None:
    bot = FakeBot()
    sent_at = scheduler_clock.current - timedelta(hours=47, minutes=45)
    row = build_message_deletion_row(sent_at=sent_at)
    removed_ids = []
    monkeypatch.setattr(
        scheduler_module,
        "delete_reminder_message_deletion",
        lambda queue_id: removed_ids.append(queue_id),
    )

    asyncio.run(scheduler_module.process_reminder_message_deletion(bot, row))

    assert bot.deleted_messages == [{"chat_id": 100, "message_id": 501}]
    assert removed_ids == [1]


def test_message_not_found_is_idempotent_success(monkeypatch) -> None:
    class MissingMessageBot(FakeBot):
        async def delete_message(self, chat_id: int, message_id: int) -> bool:
            raise TelegramBadRequest(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                message="message to delete not found",
            )

    sent_at = datetime.now(timezone.utc) - timedelta(hours=47, minutes=46)
    row = build_message_deletion_row(sent_at=sent_at)
    removed_ids = []
    monkeypatch.setattr(
        scheduler_module,
        "delete_reminder_message_deletion",
        lambda queue_id: removed_ids.append(queue_id),
    )

    asyncio.run(
        scheduler_module.process_reminder_message_deletion(
            MissingMessageBot(),
            row,
        )
    )

    assert removed_ids == [1]


def test_temporary_delete_error_is_rescheduled(monkeypatch, scheduler_clock) -> None:
    class NetworkFailureBot(FakeBot):
        async def delete_message(self, chat_id: int, message_id: int) -> bool:
            raise TelegramNetworkError(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                message="network unavailable",
            )

    sent_at = scheduler_clock.current - timedelta(hours=47, minutes=46)
    row = build_message_deletion_row(sent_at=sent_at)
    rescheduled = []
    monkeypatch.setattr(
        scheduler_module,
        "reschedule_reminder_message_deletion",
        lambda **kwargs: rescheduled.append(kwargs),
    )

    asyncio.run(
        scheduler_module.process_reminder_message_deletion(
            NetworkFailureBot(),
            row,
        )
    )

    assert rescheduled[0]["delete_attempts"] == 1
    assert "network unavailable" in rescheduled[0]["last_error"]
    assert rescheduled[0]["next_attempt_at"] == scheduler_clock.current + timedelta(
        seconds=60
    )


def test_retry_after_is_respected(monkeypatch, scheduler_clock) -> None:
    class RetryAfterBot(FakeBot):
        async def delete_message(self, chat_id: int, message_id: int) -> bool:
            raise TelegramRetryAfter(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                message="Too Many Requests",
                retry_after=120,
            )

    sent_at = scheduler_clock.current - timedelta(hours=47, minutes=46)
    row = build_message_deletion_row(sent_at=sent_at)
    rescheduled = []
    monkeypatch.setattr(
        scheduler_module,
        "reschedule_reminder_message_deletion",
        lambda **kwargs: rescheduled.append(kwargs),
    )

    asyncio.run(
        scheduler_module.process_reminder_message_deletion(RetryAfterBot(), row)
    )

    assert rescheduled[0]["next_attempt_at"] == scheduler_clock.current + timedelta(
        seconds=120
    )


def test_terminal_delete_error_removes_queue_item(monkeypatch) -> None:
    class ForbiddenBot(FakeBot):
        async def delete_message(self, chat_id: int, message_id: int) -> bool:
            raise TelegramForbiddenError(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                message="bot was blocked",
            )

    sent_at = datetime.now(timezone.utc) - timedelta(hours=47, minutes=46)
    row = build_message_deletion_row(sent_at=sent_at)
    removed_ids = []
    monkeypatch.setattr(
        scheduler_module,
        "delete_reminder_message_deletion",
        lambda queue_id: removed_ids.append(queue_id),
    )

    asyncio.run(scheduler_module.process_reminder_message_deletion(ForbiddenBot(), row))

    assert removed_ids == [1]


@pytest.mark.parametrize("age", [timedelta(hours=48), timedelta(hours=48, seconds=1)])
def test_expired_message_is_removed_without_telegram_call(
    monkeypatch, scheduler_clock, age
) -> None:
    bot = FakeBot()
    sent_at = scheduler_clock.current - age
    row = build_message_deletion_row(sent_at=sent_at)
    removed_ids = []
    monkeypatch.setattr(
        scheduler_module,
        "delete_reminder_message_deletion",
        lambda queue_id: removed_ids.append(queue_id),
    )

    asyncio.run(scheduler_module.process_reminder_message_deletion(bot, row))

    assert bot.deleted_messages == []
    assert removed_ids == [1]


def test_cleanup_error_for_one_message_does_not_block_next(monkeypatch) -> None:
    class PartiallyFailingBot(FakeBot):
        async def delete_message(self, chat_id: int, message_id: int) -> bool:
            if message_id == 501:
                raise TelegramForbiddenError(
                    method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                    message="bot was blocked",
                )
            return await super().delete_message(chat_id, message_id)

    sent_at = datetime.now(timezone.utc) - timedelta(hours=47, minutes=46)
    rows = [
        build_message_deletion_row(
            queue_id=1,
            message_id=501,
            sent_at=sent_at,
        ),
        build_message_deletion_row(
            queue_id=2,
            message_id=502,
            sent_at=sent_at,
        ),
    ]
    removed_ids = []
    monkeypatch.setattr(
        scheduler_module,
        "get_due_reminder_message_deletions",
        lambda *args, **kwargs: rows,
    )
    monkeypatch.setattr(
        scheduler_module,
        "delete_reminder_message_deletion",
        lambda queue_id: removed_ids.append(queue_id),
    )

    bot = PartiallyFailingBot()
    asyncio.run(scheduler_module.cleanup_reminder_message_deletion_queue(bot))

    assert removed_ids == [1, 2]
    assert bot.deleted_messages == [{"chat_id": 100, "message_id": 502}]


def test_schedule_reminder_message_deletion_cleanup_adds_minutely_job(
    monkeypatch,
) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    bot = FakeBot()

    scheduler_module.schedule_reminder_message_deletion_cleanup(bot)

    assert len(fake_scheduler.jobs) == 1
    job = fake_scheduler.jobs[0]
    assert job["func"] == scheduler_module.cleanup_reminder_message_deletion_queue
    assert job["trigger"] == "interval"
    assert job["minutes"] == 1
    assert job["args"] == [bot]
    assert job["id"] == "reminder-message-deletion-cleanup"
    assert job["max_instances"] == 1
    assert job["coalesce"] is True
    assert "next_run_time" in job


def test_schedule_reminder_delivery_worker_has_explicit_misfire_grace(
    monkeypatch,
) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    bot = FakeBot()

    scheduler_module.schedule_reminder_delivery_worker(bot)

    assert len(fake_scheduler.jobs) == 1
    job = fake_scheduler.jobs[0]
    assert job["func"] == scheduler_module.process_due_reminder_deliveries
    assert job["id"] == "reminder-delivery-worker"
    assert job["minutes"] == 1
    assert job["max_instances"] == 1
    assert job["coalesce"] is True
    assert job["misfire_grace_time"] == 60


def test_schedule_reminder_delivery_retention_cleanup_adds_bounded_job(
    monkeypatch,
) -> None:
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)

    scheduler_module.schedule_reminder_delivery_retention_cleanup()

    assert len(fake_scheduler.jobs) == 1
    job = fake_scheduler.jobs[0]
    assert job["func"] == scheduler_module.cleanup_terminal_reminder_deliveries
    assert job["id"] == "reminder-delivery-retention-cleanup"
    assert job["hours"] == 6
    assert job["max_instances"] == 1
    assert job["coalesce"] is True
    assert job["misfire_grace_time"] == 60


def test_cleanup_terminal_reminder_deliveries_uses_retention_and_batch(
    monkeypatch,
    scheduler_clock,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_delete(**kwargs) -> int:
        calls.append(kwargs)
        return 3

    monkeypatch.setattr(
        scheduler_module,
        "delete_terminal_reminder_delivery_occurrences",
        fake_delete,
    )

    asyncio.run(scheduler_module.cleanup_terminal_reminder_deliveries())

    assert len(calls) == 1
    assert calls[0]["limit"] == 1000
    assert calls[0]["expired_before"] == scheduler_clock.current - timedelta(days=7)


def test_cleanup_terminal_reminder_deliveries_drains_backlog_in_yielding_batches(
    monkeypatch,
) -> None:
    calls: list[dict[str, object]] = []
    deleted_batches = iter((1000, 1000, 3))
    yielded_delays: list[float] = []

    def fake_delete(**kwargs) -> int:
        calls.append(kwargs)
        return next(deleted_batches)

    async def fake_sleep(delay: float) -> None:
        yielded_delays.append(delay)

    monkeypatch.setattr(
        scheduler_module,
        "delete_terminal_reminder_delivery_occurrences",
        fake_delete,
    )
    monkeypatch.setattr(scheduler_module.asyncio, "sleep", fake_sleep)

    asyncio.run(scheduler_module.cleanup_terminal_reminder_deliveries())

    assert len(calls) == 3
    assert {call["limit"] for call in calls} == {1000}
    assert len({call["expired_before"] for call in calls}) == 1
    assert yielded_delays == [0, 0]


def test_cleanup_with_empty_persistent_queue_does_nothing(monkeypatch) -> None:
    bot = FakeBot()
    monkeypatch.setattr(
        scheduler_module,
        "get_due_reminder_message_deletions",
        lambda *args, **kwargs: [],
    )

    asyncio.run(scheduler_module.cleanup_reminder_message_deletion_queue(bot))

    assert bot.deleted_messages == []


def test_persistent_queue_is_processed_after_restart_and_only_once(
    monkeypatch,
    tmp_path,
) -> None:
    test_db_path = tmp_path / "test_reminders.db"
    monkeypatch.setattr(database_module, "DB_PATH", test_db_path)
    database_module.init_db()

    sent_at = datetime.now(timezone.utc) - timedelta(hours=47, minutes=46)
    database_module.enqueue_reminder_message_deletion(
        reminder_id=12,
        chat_id=100,
        message_id=501,
        sent_at=sent_at,
        delete_at=sent_at + scheduler_module.MESSAGE_DELETION_DELAY,
    )

    # A second initialization represents a process restart over the same SQLite file.
    database_module.init_db()
    bot = FakeBot()

    asyncio.run(scheduler_module.cleanup_reminder_message_deletion_queue(bot))
    asyncio.run(scheduler_module.cleanup_reminder_message_deletion_queue(bot))

    assert bot.deleted_messages == [{"chat_id": 100, "message_id": 501}]
    assert (
        database_module.get_due_reminder_message_deletions(
            datetime.now(timezone.utc),
            limit=10,
        )
        == []
    )
