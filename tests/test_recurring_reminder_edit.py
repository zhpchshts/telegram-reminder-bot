from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers import base as scheduler_base
from apscheduler.schedulers.background import BackgroundScheduler

from app import api as api_module
from app import database as database_module
from app import reminder_service as reminder_service_module
from app import scheduler as scheduler_module
from app.api import (
    build_validated_reminder_update_data,
    preview_tma_reminder,
)
from app.api_models import (
    ReminderCreateRequest,
    ReminderPreviewRequest,
    ReminderUpdateRequest,
)
from app.reminder_models import ReminderReadData


TIMEZONE_NAME = "Asia/Yekaterinburg"
TIMEZONE = ZoneInfo(TIMEZONE_NAME)
TEST_DELIVERY_TRACKING_STARTED_AT = datetime.fromisoformat("2026-07-01T00:00:00+00:00")


def build_current_reminder(
    *,
    schedule_type: str,
    start_at: datetime,
    interval_days: int | None = None,
    interval_weeks: int | None = None,
    day_of_week: str | None = None,
    month_week_number: int | None = None,
    month_day: int | None = None,
) -> ReminderReadData:
    return ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Проверить релиз",
        schedule_type=schedule_type,
        start_at=start_at,
        timezone_name=TIMEZONE_NAME,
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=interval_days,
        interval_weeks=interval_weeks,
        day_of_week=day_of_week,
        month_week_number=month_week_number,
        month_day=month_day,
    )


def test_repeating_every_days_edit_preserves_anchor_date_and_updates_time() -> None:
    current_reminder = build_current_reminder(
        schedule_type="every_days",
        start_at=datetime(2024, 1, 5, 10, 0, tzinfo=TIMEZONE),
        interval_days=7,
    )
    request = ReminderCreateRequest(
        reminder_text="Проверить релиз",
        schedule_type="every_days",
        start_at=datetime(2099, 12, 31, 9, 30),
        timezone_name=TIMEZONE_NAME,
        interval_days=7,
    )

    data = build_validated_reminder_update_data(
        current_reminder=current_reminder,
        request=request,
    )

    assert data.start_at == datetime(2024, 1, 5, 9, 30, tzinfo=TIMEZONE)
    assert data.interval_days == 7


def test_repeating_weekly_edit_rebuilds_anchor_for_changed_weekday() -> None:
    current_reminder = build_current_reminder(
        schedule_type="every_week",
        start_at=datetime(2024, 1, 3, 10, 0, tzinfo=TIMEZONE),
        interval_weeks=2,
        day_of_week="WED",
    )
    request = ReminderCreateRequest(
        reminder_text="Проверить релиз",
        schedule_type="every_week",
        start_at=datetime(2099, 12, 31, 9, 30),
        timezone_name=TIMEZONE_NAME,
        interval_weeks=2,
        day_of_week="MON",
    )

    data = build_validated_reminder_update_data(
        current_reminder=current_reminder,
        request=request,
    )

    assert data.start_at == datetime(2024, 1, 8, 9, 30, tzinfo=TIMEZONE)
    assert data.day_of_week == "MON"
    assert data.interval_weeks == 2


def test_repeating_monthly_day_edit_rebuilds_anchor_for_changed_day() -> None:
    current_reminder = build_current_reminder(
        schedule_type="monthly_day",
        start_at=datetime(2024, 1, 15, 10, 0, tzinfo=TIMEZONE),
        month_day=15,
    )
    request = ReminderCreateRequest(
        reminder_text="Проверить релиз",
        schedule_type="monthly_day",
        start_at=datetime(2099, 12, 31, 9, 30),
        timezone_name=TIMEZONE_NAME,
        month_day=10,
    )

    data = build_validated_reminder_update_data(
        current_reminder=current_reminder,
        request=request,
    )

    assert data.start_at == datetime(2024, 2, 10, 9, 30, tzinfo=TIMEZONE)
    assert data.month_day == 10


def test_repeating_yearly_edit_uses_selected_month_and_day_without_reference_year() -> (
    None
):
    current_reminder = build_current_reminder(
        schedule_type="yearly_date",
        start_at=datetime(2023, 6, 1, 10, 0, tzinfo=TIMEZONE),
    )
    request = ReminderCreateRequest(
        reminder_text="Проверить релиз",
        schedule_type="yearly_date",
        start_at=datetime(2000, 2, 29, 9, 30),
        timezone_name=TIMEZONE_NAME,
    )

    data = build_validated_reminder_update_data(
        current_reminder=current_reminder,
        request=request,
    )

    assert data.start_at == datetime(2024, 2, 29, 9, 30, tzinfo=TIMEZONE)


@pytest.fixture
def edit_now(monkeypatch):
    now = datetime(2026, 12, 6, 7, tzinfo=UTC)  # 12:00 in Yekaterinburg

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    for module in (
        api_module,
        scheduler_module,
        scheduler_base,
        database_module,
        reminder_service_module,
    ):
        monkeypatch.setattr(module, "datetime", Clock)
    database_module.init_db()
    return now


@pytest.fixture
def paused_scheduler(monkeypatch, edit_now):
    runtime = BackgroundScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler_module, "scheduler", runtime)
    runtime.start(paused=True)
    try:
        yield runtime
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    ("start", "hours", "end", "expected"),
    [
        ("08:00", 4, None, "06 12:00"),
        ("08:01", 4, "12:01", "06 12:01"),
        ("08:01", 4, "12:00", "07 08:01"),
        ("08:00", 20, "22:00", "07 08:00"),
        ("08:00", 23, None, "07 07:00"),
        ("00:00", 5, None, "06 15:00"),
        ("23:59", 1, None, "06 23:59"),
    ],
)
def test_hourly_create_today_uses_first_remaining_slot(
    edit_now, paused_scheduler, start, hours, end, expected
) -> None:
    request = ReminderCreateRequest(
        reminder_text="Перерыв",
        schedule_type="every_hours",
        start_at=datetime.fromisoformat(f"2026-12-06T{start}"),
        interval_hours=hours,
        window_end=end,
        timezone_name=TIMEZONE_NAME,
    )
    preview = preview_tma_reminder(
        ReminderPreviewRequest(**request.model_dump()), _chat_id=100
    )
    saved = api_module.create_tma_reminder(request, 100, object())
    scheduled = datetime.fromisoformat(f"2026-12-{expected}").replace(tzinfo=TIMEZONE)
    assert preview.next_run_at == saved.next_run_at == scheduled
    assert (
        preview.start_at == saved.start_at == request.start_at.replace(tzinfo=TIMEZONE)
    )
    assert saved.period == preview.period
    if hours == 20:
        assert saved.period == "ежедневно в 08:00"
    stored = api_module.get_active_reminder_for_chat(reminder_id=saved.id, chat_id=100)
    assert scheduler_module.get_latest_unhandled_run_at(stored, now=edit_now) == (
        edit_now if scheduled == edit_now else None
    )


@pytest.mark.parametrize(
    ("start", "hours", "window", "visible", "first", "second"),
    [
        ("07 13:00", 4, True, "07 08:00", "07 16:00", "07 20:00"),
        ("07 13:00", 5, True, "07 08:00", "07 13:00", "07 18:00"),
        ("07 13:00", 20, True, "07 08:00", "08 08:00", "09 08:00"),
        ("07 20:01", 4, True, "07 08:00", "08 08:00", "08 12:00"),
        ("07 06:30", 4, True, "07 08:00", "07 08:00", "07 12:00"),
        ("05 13:15", 5, True, "05 08:00", "06 13:00", "06 18:00"),
        ("05 08:00", 5, False, "05 08:00", "06 14:00", "06 19:00"),
    ],
)
def test_stored_hourly_schedule_survives_restore_preview_and_text_edit(
    edit_now, paused_scheduler, start, hours, window, visible, first, second
) -> None:
    def local(value):
        return datetime.fromisoformat(f"2026-12-{value}").replace(tzinfo=TIMEZONE)

    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        start_at=local(start),
        interval_hours=hours,
        window_start="08:00" if window else None,
        window_end="22:00" if window else None,
        timezone=TIMEZONE_NAME,
    )
    database_module.init_db()
    bot = object()

    def restore():
        stored = api_module.get_active_reminder_for_chat(
            reminder_id=reminder_id, chat_id=100
        )
        assert stored.start_at == local(start)
        assert scheduler_module.reconcile_reminder_job(bot, stored, now=edit_now)
        job = paused_scheduler.get_job(str(reminder_id))
        assert job.next_run_time == local(first)
        assert job.trigger.get_next_fire_time(job.next_run_time, edit_now) == local(
            second
        )
        if window:
            night = local(first).replace(hour=23)
            next_morning = night.replace(hour=8) + timedelta(days=1)
            assert job.trigger.get_next_fire_time(None, night) == next_morning
        [item] = api_module.get_tma_reminders(chat_id=100)
        assert item.start_at == local(visible)
        assert item.next_run_at == local(first)
        return item

    original = restore()
    request = ReminderUpdateRequest(
        expected_revision=original.revision,
        reminder_text="Пора отдохнуть",
        schedule_type=original.schedule_type,
        start_at=original.start_at.replace(tzinfo=None),
        timezone_name=original.timezone_name,
        interval_hours=original.interval_hours,
        window_end=original.window_end,
    )
    preview = preview_tma_reminder(
        ReminderPreviewRequest(reminder_id=reminder_id, **request.model_dump()),
        _chat_id=100,
    )
    assert preview.start_at == local(visible)
    assert preview.next_run_at == local(first)
    saved = api_module.update_tma_reminder(reminder_id, request, 100, bot)
    paused_scheduler.remove_job(str(reminder_id))
    assert restore() == saved

    # Choosing a new start replaces the old first-day cutoff, even when the
    # original date was in the past or the first delivery had been deferred.
    changed = request.model_copy(
        update={
            "expected_revision": saved.revision,
            "start_at": local("06 09:15").replace(tzinfo=None),
            "interval_hours": 5,
        }
    )
    rescheduled = api_module.update_tma_reminder(reminder_id, changed, 100, bot)
    assert rescheduled.start_at == local("06 09:15")
    assert rescheduled.next_run_at == local("06 14:15")
    assert rescheduled.window_end == original.window_end


@pytest.mark.parametrize("use_form_time", [False, True])
@pytest.mark.parametrize(
    ("start", "end", "next_run"),
    [
        ("2027-03-28T02:30:00+01:00", None, "2027-03-28T03:00:00+02:00"),
        ("2027-03-28T02:30:00+01:00", "20:00", "2027-03-28T03:00:00+02:00"),
        ("2026-12-05T08:15:30+01:00", None, "2026-12-06T08:15:30+01:00"),
        ("2027-10-31T02:30:00+01:00", None, "2027-10-31T02:30:00+01:00"),
    ],
)
def test_hourly_text_edit_preserves_saved_local_time_and_next_run(
    paused_scheduler, use_form_time, start, end, next_run
) -> None:
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        start_at=datetime.fromisoformat(start),
        timezone="Europe/Berlin",
        interval_hours=4,
        window_start="02:30" if end else None,
        window_end=end,
    )
    [original] = api_module.get_tma_reminders(chat_id=100)
    # The API returns an offset. The Mini App sends only local date and minutes.
    returned_start = original.model_dump(mode="json")["start_at"]
    assert returned_start == start
    fields = dict(
        expected_revision=original.revision,
        reminder_text="Перерыв на чай",
        schedule_type=original.schedule_type,
        start_at=returned_start[:16] if use_form_time else returned_start,
        timezone_name=original.timezone_name,
        interval_hours=original.interval_hours,
        window_end=original.window_end,
    )
    preview = preview_tma_reminder(
        ReminderPreviewRequest(reminder_id=reminder_id, **fields), _chat_id=100
    )
    assert preview.start_at.isoformat() == start
    assert preview.next_run_at.isoformat() == next_run
    saved = api_module.update_tma_reminder(
        reminder_id, ReminderUpdateRequest(**fields), 100, object()
    )
    assert saved.reminder_text == fields["reminder_text"]
    assert saved.start_at.isoformat() == start
    assert saved.next_run_at.isoformat() == next_run
    assert api_module.get_tma_reminders(chat_id=100) == [saved]


def test_yearly_time_edits_keep_first_date_through_save_and_restore(
    edit_now, paused_scheduler
) -> None:
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Годовщина",
        schedule_type="yearly_date",
        start_at=datetime(2027, 11, 15, 13, tzinfo=TIMEZONE),
        timezone=TIMEZONE_NAME,
    )
    bot = object()
    for revision, minute in [(1, 30), (2, 0)]:
        expected = datetime(2027, 11, 15, 12, minute, tzinfo=TIMEZONE)
        request = ReminderUpdateRequest(
            expected_revision=revision,
            reminder_text="Годовщина",
            schedule_type="yearly_date",
            start_at=datetime(2000, 11, 15, 12, minute),
            timezone_name=TIMEZONE_NAME,
        )
        preview = preview_tma_reminder(
            ReminderPreviewRequest(reminder_id=reminder_id, **request.model_dump()),
            _chat_id=100,
        )
        assert preview.start_at == preview.next_run_at == expected

        saved = api_module.update_tma_reminder(reminder_id, request, 100, bot)
        [reloaded] = api_module.get_tma_reminders(chat_id=100)
        assert saved == reloaded
        assert saved.revision == revision + 1
        assert saved.start_at == saved.next_run_at == expected

        stored = api_module.get_active_reminder_for_chat(
            reminder_id=reminder_id, chat_id=100
        )
        assert stored.start_at == expected
        paused_scheduler.remove_job(str(reminder_id))
        assert scheduler_module.reconcile_reminder_job(bot, stored, now=edit_now)
        assert paused_scheduler.get_job(str(reminder_id)).next_run_time == expected


@pytest.mark.parametrize(
    ("text", "completion"),
    [("Памятная дата", False), ("Годовщина", True)],
    ids=["text-only", "completion-only"],
)
def test_yearly_metadata_edit_preserves_deferred_first_run(
    paused_scheduler, text, completion
) -> None:
    deferred = datetime(2029, 11, 15, 12, 30, tzinfo=TIMEZONE)
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Годовщина",
        schedule_type="yearly_date",
        start_at=deferred,
        timezone=TIMEZONE_NAME,
    )
    request = ReminderUpdateRequest(
        expected_revision=1,
        reminder_text=text,
        schedule_type="yearly_date",
        start_at=datetime(2000, 11, 15, 12, 30),
        timezone_name=TIMEZONE_NAME,
        requires_completion=completion,
        repeat_interval_minutes=60 if completion else None,
    )
    saved = api_module.update_tma_reminder(reminder_id, request, 100, object())

    assert saved.start_at == saved.next_run_at == deferred
    assert saved.reminder_text == text
    assert saved.requires_completion == completion


@pytest.mark.parametrize(
    ("anchor", "requested", "expected"),
    [
        ("2024-12-05T23:00", "2000-12-05T22:00", "2026-12-05T22:00"),
        ("2024-12-05T23:00", "2000-12-05T20:30", "2027-12-05T20:30"),
        ("2024-02-29T13:00", "2000-02-29T12:30", "2028-02-29T12:30"),
    ],
    ids=["still-ahead-locally", "already-passed-locally", "leap-day"],
)
def test_yearly_edit_next_run_uses_reminder_local_time(
    edit_now, anchor, requested, expected
) -> None:
    # It is still December 5, 21:00 in Honolulu at the frozen UTC instant.
    local_zone = ZoneInfo("Pacific/Honolulu")
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Годовщина",
        schedule_type="yearly_date",
        start_at=datetime.fromisoformat(anchor).replace(tzinfo=local_zone),
        timezone=local_zone.key,
    )
    preview = preview_tma_reminder(
        ReminderPreviewRequest(
            reminder_id=reminder_id,
            expected_revision=1,
            reminder_text="Годовщина",
            schedule_type="yearly_date",
            start_at=datetime.fromisoformat(requested),
            timezone_name=local_zone.key,
        ),
        _chat_id=100,
    )
    assert preview.next_run_at == datetime.fromisoformat(expected).replace(
        tzinfo=local_zone
    )


@pytest.mark.parametrize(
    ("schedule_type", "fields"),
    [
        ("monthly_day", {"month_day": 15}),
        ("monthly_weekday", {"month_week_number": 3, "day_of_week": "MON"}),
    ],
)
def test_monthly_edit_keeps_same_date_when_time_moves_earlier(
    edit_now, schedule_type, fields
) -> None:
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Проверить релиз",
        schedule_type=schedule_type,
        start_at=datetime(2027, 11, 15, 13, tzinfo=TIMEZONE),
        timezone=TIMEZONE_NAME,
        **fields,
    )
    preview = preview_tma_reminder(
        ReminderPreviewRequest(
            reminder_id=reminder_id,
            expected_revision=1,
            reminder_text="Проверить релиз",
            schedule_type=schedule_type,
            start_at=datetime(2027, 11, 15, 12, 30),
            timezone_name=TIMEZONE_NAME,
            **fields,
        ),
        _chat_id=100,
    )
    assert (
        preview.start_at
        == preview.next_run_at
        == datetime(2027, 11, 15, 12, 30, tzinfo=TIMEZONE)
    )


def test_repeating_edit_preview_returns_calculated_next_run_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_reminder = build_current_reminder(
        schedule_type="every_days",
        start_at=datetime(2024, 1, 5, 10, 0, tzinfo=TIMEZONE),
        interval_days=7,
    )
    expected_next_run_at = datetime(2026, 7, 3, 9, 30, tzinfo=TIMEZONE)

    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda *, reminder_id, chat_id: (
            current_reminder if reminder_id == 42 and chat_id == 100 else None
        ),
    )
    monkeypatch.setattr(
        api_module,
        "get_next_run_at_for_schedule",
        lambda **_kwargs: expected_next_run_at,
    )

    result = preview_tma_reminder(
        request=ReminderPreviewRequest(
            reminder_id=42,
            expected_revision=current_reminder.revision,
            reminder_text="Проверить релиз",
            schedule_type="every_days",
            start_at=datetime(2099, 12, 31, 9, 30),
            timezone_name=TIMEZONE_NAME,
            interval_days=7,
        ),
        _chat_id=100,
    )

    assert result.start_at == datetime(2024, 1, 5, 9, 30, tzinfo=TIMEZONE)
    assert result.next_run_at == expected_next_run_at


def test_repeating_monthly_weekday_edit_rebuilds_anchor_for_changed_weekday() -> None:
    current_reminder = build_current_reminder(
        schedule_type="monthly_weekday",
        start_at=datetime(2024, 1, 1, 10, 0, tzinfo=TIMEZONE),
        day_of_week="MON",
        month_week_number=1,
    )
    request = ReminderCreateRequest(
        reminder_text="Проверить релиз",
        schedule_type="monthly_weekday",
        start_at=datetime(2099, 12, 31, 9, 30),
        timezone_name=TIMEZONE_NAME,
        day_of_week="TUE",
        month_week_number=2,
    )

    data = build_validated_reminder_update_data(
        current_reminder=current_reminder,
        request=request,
    )

    assert data.start_at == datetime(2024, 1, 9, 9, 30, tzinfo=TIMEZONE)
    assert data.day_of_week == "TUE"
    assert data.month_week_number == 2
