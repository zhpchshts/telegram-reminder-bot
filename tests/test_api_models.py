from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.api_models import (
    ChatTimezoneResponse,
    ChatTimezoneUpdateRequest,
    CompletionRepeatIntervalOption,
    DeleteReminderResponse,
    ReminderCreateRequest,
    ReminderFormOptionsResponse,
    ReminderPreviewRequest,
    ReminderPreviewResponse,
    ReminderResponse,
    ReminderScheduleTypeOption,
    ReminderUpdateRequest,
    TmaBootstrapResponse,
    TmaContextResponse,
    WeekdayOption,
    build_created_reminder_response,
    build_reminder_create_data,
    build_reminder_form_options_response,
    build_reminder_period,
    build_reminder_preview_response,
    build_reminder_response,
    build_tma_bootstrap_response,
    build_tma_context_response,
    normalize_start_at,
)
from app.constants import SQLITE_INT64_MAX
from app.reminder_models import ReminderCreateData, ReminderReadData

TEST_DELIVERY_TRACKING_STARTED_AT = datetime(2026, 7, 1, tzinfo=UTC)


def test_build_reminder_response() -> None:
    start_at = datetime(2099, 6, 10, 12, 12)
    next_run_at = datetime(2099, 6, 13, 7, 12, tzinfo=UTC)

    result = build_reminder_response(
        ReminderReadData(
            id=42,
            chat_id=100,
            reminder_text="Проверить релиз",
            delete_after_two_days=True,
            schedule_type="every_days",
            start_at=start_at,
            timezone_name="Asia/Yekaterinburg",
            delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
            interval_days=3,
        ),
        next_run_at=next_run_at,
    )

    assert result == ReminderResponse(
        id=42,
        chat_id=100,
        reminder_text="Проверить релиз",
        delete_after_two_days=True,
        schedule_type="every_days",
        start_at=start_at,
        timezone_name="Asia/Yekaterinburg",
        is_repeating=True,
        period="раз в 3 дня",
        next_run_at=next_run_at,
        interval_days=3,
    )


def test_normalize_start_at_adds_timezone_to_naive_datetime() -> None:
    result = normalize_start_at(
        datetime(2099, 6, 10, 12, 12),
        "Asia/Yekaterinburg",
    )

    assert result.tzinfo is not None
    assert result.isoformat() == "2099-06-10T12:12:00+05:00"


@pytest.mark.parametrize("response_kind", ["created", "stored"])
def test_reminder_response_explains_gap_without_changing_calendar_anchor(
    response_kind,
) -> None:
    fields = {
        "reminder_text": "Проверить часы",
        "schedule_type": "every_days",
        "start_at": datetime.fromisoformat("2026-03-29T02:30:00+01:00"),
        "timezone_name": "Europe/Berlin",
        "interval_days": 1,
    }
    next_run = datetime.fromisoformat("2026-03-29T03:00:00+02:00")
    if response_kind == "created":
        result = build_created_reminder_response(
            reminder_id=42,
            chat_id=100,
            data=ReminderCreateData(**fields),
            next_run_at=next_run,
        )
    else:
        result = build_reminder_response(
            ReminderReadData(
                id=42,
                chat_id=100,
                delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
                **fields,
            ),
            next_run_at=next_run,
        )
    assert result.start_at.isoformat() == "2026-03-29T02:30:00+01:00"
    assert result.next_run_at.isoformat() == "2026-03-29T03:00:00+02:00"
    assert result.next_run_notice == (
        "Из-за перевода часов 29.03.2026 время 02:30 пропускается. "
        "Напоминание запланировано на 03:00 (Europe/Berlin)."
    )


@pytest.mark.parametrize("schedule_type", ["once", "every_days"])
def test_preview_notice_explains_gap_across_midnight(schedule_type) -> None:
    data = ReminderCreateData(
        reminder_text="Проверить часы",
        schedule_type=schedule_type,
        start_at=datetime.fromisoformat("2027-03-27T23:30:00-02:00"),
        timezone_name="America/Nuuk",
        interval_days=1 if schedule_type == "every_days" else None,
    )
    result = build_reminder_preview_response(
        data, next_run_at=datetime.fromisoformat("2027-03-28T00:00:00-01:00")
    )
    assert result.next_run_notice == (
        "Из-за перевода часов 27.03.2027 время 23:30 пропускается. "
        "Напоминание запланировано на 28.03.2027 в 00:00 (America/Nuuk)."
    )


def test_normalize_start_at_converts_aware_datetime_to_timezone() -> None:
    result = normalize_start_at(
        datetime(2099, 6, 10, 7, 12, tzinfo=UTC),
        "Asia/Yekaterinburg",
    )

    assert result.isoformat() == "2099-06-10T12:12:00+05:00"


def test_build_reminder_create_data() -> None:
    result = build_reminder_create_data(
        ReminderCreateRequest(
            reminder_text="Проверить релиз",
            delete_after_two_days=True,
            schedule_type="every_days",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            interval_days=3,
        )
    )

    assert result == ReminderCreateData(
        reminder_text="Проверить релиз",
        delete_after_two_days=True,
        schedule_type="every_days",
        start_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        interval_days=3,
    )


def test_build_reminder_create_data_clears_disabled_completion_interval() -> None:
    request = ReminderCreateRequest(
        reminder_text="Проверить релиз",
        schedule_type="once",
        start_at=datetime(2099, 6, 10, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        requires_completion=False,
        repeat_interval_minutes=60,
    )

    result = build_reminder_create_data(request)

    assert result.requires_completion is False
    assert result.repeat_interval_minutes is None


def test_reminder_create_request_defaults_auto_delete_to_false() -> None:
    request = ReminderCreateRequest(
        reminder_text="Проверить релиз",
        schedule_type="once",
        start_at=datetime(2099, 6, 10, 12, 12),
        timezone_name="Asia/Yekaterinburg",
    )

    assert request.delete_after_two_days is False


@pytest.mark.parametrize(
    "request_model",
    [ReminderUpdateRequest, ReminderPreviewRequest],
)
def test_reminder_mutation_request_rejects_revision_above_sqlite_int64(
    request_model,
) -> None:
    with pytest.raises(ValidationError):
        request_model(
            reminder_text="Проверить релиз",
            schedule_type="once",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            expected_revision=SQLITE_INT64_MAX + 1,
        )


@pytest.mark.parametrize("invalid_value", [0, 1, "true", "false"])
def test_reminder_create_request_requires_strict_boolean(
    invalid_value: object,
) -> None:
    with pytest.raises(ValidationError):
        ReminderCreateRequest(
            reminder_text="Проверить релиз",
            delete_after_two_days=invalid_value,
            schedule_type="once",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
        )


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("interval_days", "3"),
        ("interval_weeks", 5_201),
        ("day_of_week", "FUNDAY"),
        ("schedule_type", "daily"),
        ("reminder_kind", "command"),
    ],
)
def test_reminder_create_request_rejects_invalid_contract_values(
    field_name: str,
    invalid_value: object,
) -> None:
    values = {
        "reminder_text": "Проверить релиз",
        "schedule_type": "once",
        "start_at": datetime(2099, 6, 10, 12, 12),
        "timezone_name": "Asia/Yekaterinburg",
        field_name: invalid_value,
    }

    with pytest.raises(ValidationError):
        ReminderCreateRequest(**values)


def test_reminder_create_request_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ReminderCreateRequest(
            reminder_text="Проверить релиз",
            schedule_type="once",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            chat_id=999,
        )


@pytest.mark.parametrize(
    "request_model",
    [ReminderCreateRequest, ReminderPreviewRequest, ReminderUpdateRequest],
)
@pytest.mark.parametrize(
    ("options", "limit"),
    [
        ({}, 500),
        ({"requires_completion": True, "repeat_interval_minutes": 60}, 500),
        ({"reminder_kind": "weather"}, 600),
    ],
)
def test_reminder_request_text_length_by_kind(request_model, options, limit) -> None:
    values = {
        "schedule_type": "once",
        "start_at": datetime(2099, 6, 10, 12, 12),
        "timezone_name": "Asia/Yekaterinburg",
        **options,
    }
    if request_model is ReminderUpdateRequest:
        values["expected_revision"] = 1
    text = "🌷" * limit
    assert request_model(reminder_text=text, **values).reminder_text == text
    with pytest.raises(ValidationError, match=f"at most {limit} characters") as error:
        request_model(reminder_text=text + "я", **values)

    issue = error.value.errors()[0]
    assert issue["loc"] == ("reminder_text",)
    assert issue["type"] == "string_too_long"
    assert issue["ctx"]["max_length"] == limit


def test_build_created_reminder_response() -> None:
    start_at = datetime.fromisoformat("2099-06-10T12:12:00+05:00")
    next_run_at = datetime(2099, 6, 13, 7, 12, tzinfo=UTC)

    result = build_created_reminder_response(
        reminder_id=42,
        chat_id=100,
        data=ReminderCreateData(
            reminder_text="Проверить релиз",
            schedule_type="every_days",
            start_at=start_at,
            timezone_name="Asia/Yekaterinburg",
            interval_days=3,
        ),
        next_run_at=next_run_at,
    )

    assert result == ReminderResponse(
        id=42,
        chat_id=100,
        reminder_text="Проверить релиз",
        schedule_type="every_days",
        start_at=start_at,
        timezone_name="Asia/Yekaterinburg",
        is_repeating=True,
        period="раз в 3 дня",
        next_run_at=next_run_at,
        interval_days=3,
    )


def test_chat_timezone_response() -> None:
    assert ChatTimezoneResponse(
        chat_id=100,
        timezone_name="Asia/Yekaterinburg",
    ).model_dump() == {
        "chat_id": 100,
        "timezone_name": "Asia/Yekaterinburg",
    }


def test_chat_timezone_update_request() -> None:
    assert ChatTimezoneUpdateRequest(
        timezone_name="Europe/Moscow",
    ).model_dump() == {
        "timezone_name": "Europe/Moscow",
    }


def test_delete_reminder_response() -> None:
    assert DeleteReminderResponse(
        id=42,
        chat_id=100,
        deleted=True,
    ).model_dump() == {
        "id": 42,
        "chat_id": 100,
        "deleted": True,
    }


def test_build_tma_context_response() -> None:
    result = build_tma_context_response(
        auth_date=1_700_000_000,
        user={
            "id": 123,
            "first_name": "Eugene",
        },
        chat={
            "id": 100,
            "type": "group",
            "title": "Home",
        },
        chat_id=100,
        timezone_name="Asia/Yekaterinburg",
        chat_type="group",
        start_param="chat_100",
    )

    assert result == TmaContextResponse(
        auth_date=1_700_000_000,
        user={
            "id": 123,
            "first_name": "Eugene",
        },
        chat={
            "id": 100,
            "type": "group",
            "title": "Home",
        },
        chat_id=100,
        timezone_name="Asia/Yekaterinburg",
        chat_type="group",
        start_param="chat_100",
    )


def test_build_reminder_form_options_response() -> None:
    result = build_reminder_form_options_response()

    assert result == ReminderFormOptionsResponse(
        schedule_types=[
            ReminderScheduleTypeOption(
                value="once",
                label="Один раз",
                required_fields=[],
            ),
            ReminderScheduleTypeOption(
                value="yearly_date",
                label="Каждый год",
                required_fields=[],
            ),
            ReminderScheduleTypeOption(
                value="every_hours",
                label="Интервал в часах",
                required_fields=["interval_hours"],
            ),
            ReminderScheduleTypeOption(
                value="every_days",
                label="Интервал в днях",
                required_fields=["interval_days"],
            ),
            ReminderScheduleTypeOption(
                value="every_week",
                label="Интервал в неделях",
                required_fields=["interval_weeks", "day_of_week"],
            ),
            ReminderScheduleTypeOption(
                value="monthly_weekday",
                label="Месяц · день недели",
                required_fields=["month_week_number", "day_of_week"],
            ),
            ReminderScheduleTypeOption(
                value="monthly_day",
                label="Месяц · число",
                required_fields=["month_day"],
            ),
        ],
        weekdays=[
            WeekdayOption(value="MON", label="Понедельник"),
            WeekdayOption(value="TUE", label="Вторник"),
            WeekdayOption(value="WED", label="Среда"),
            WeekdayOption(value="THU", label="Четверг"),
            WeekdayOption(value="FRI", label="Пятница"),
            WeekdayOption(value="SAT", label="Суббота"),
            WeekdayOption(value="SUN", label="Воскресенье"),
        ],
        month_week_numbers=[1, 2, 3, 4, 5],
        month_days=[*range(1, 32), 0],
        completion_repeat_intervals=[
            CompletionRepeatIntervalOption(value=15, label="15 минут"),
            CompletionRepeatIntervalOption(value=30, label="30 минут"),
            CompletionRepeatIntervalOption(value=60, label="1 час"),
            CompletionRepeatIntervalOption(value=120, label="2 часа"),
            CompletionRepeatIntervalOption(value=240, label="4 часа"),
            CompletionRepeatIntervalOption(value=480, label="8 часов"),
            CompletionRepeatIntervalOption(value=720, label="12 часов"),
            CompletionRepeatIntervalOption(value=1440, label="24 часа"),
        ],
        completion_reminder_text_max_length=500,
        reminder_text_max_length=500,
        weather_reminder_text_max_length=600,
        weather_location_max_length=100,
        weather_location_max_count=5,
    )


def test_build_tma_bootstrap_response() -> None:
    start_at = datetime(2099, 6, 10, 12, 12)

    result = build_tma_bootstrap_response(
        auth_date=1_700_000_000,
        user={
            "id": 123,
            "first_name": "Eugene",
        },
        chat={
            "id": 100,
            "type": "group",
            "title": "Home",
        },
        chat_id=100,
        timezone_name="Asia/Yekaterinburg",
        chat_type="group",
        start_param="chat_100",
        active_reminders=[
            ReminderResponse(
                id=42,
                chat_id=100,
                reminder_text="Проверить релиз",
                schedule_type="every_days",
                start_at=start_at,
                timezone_name="Asia/Yekaterinburg",
                is_repeating=True,
                period="раз в 3 дня",
                interval_days=3,
            )
        ],
    )

    assert result == TmaBootstrapResponse(
        context=TmaContextResponse(
            auth_date=1_700_000_000,
            user={
                "id": 123,
                "first_name": "Eugene",
            },
            chat={
                "id": 100,
                "type": "group",
                "title": "Home",
            },
            chat_id=100,
            timezone_name="Asia/Yekaterinburg",
            chat_type="group",
            start_param="chat_100",
        ),
        reminder_options=build_reminder_form_options_response(),
        active_reminders=[
            ReminderResponse(
                id=42,
                chat_id=100,
                reminder_text="Проверить релиз",
                schedule_type="every_days",
                start_at=start_at,
                timezone_name="Asia/Yekaterinburg",
                is_repeating=True,
                period="раз в 3 дня",
                interval_days=3,
            )
        ],
    )


def test_build_reminder_preview_response_for_repeating_reminder() -> None:
    start_at = datetime.fromisoformat("2099-06-10T12:12:00+05:00")

    result = build_reminder_preview_response(
        ReminderCreateData(
            reminder_text="Проверить релиз",
            schedule_type="every_days",
            start_at=start_at,
            timezone_name="Asia/Yekaterinburg",
            interval_days=3,
        )
    )

    assert result == ReminderPreviewResponse(
        reminder_text="Проверить релиз",
        schedule_type="every_days",
        start_at=start_at,
        timezone_name="Asia/Yekaterinburg",
        is_repeating=True,
        period="раз в 3 дня",
    )


def test_build_reminder_preview_response_for_once_reminder() -> None:
    start_at = datetime.fromisoformat("2099-06-10T12:12:00+05:00")

    result = build_reminder_preview_response(
        ReminderCreateData(
            reminder_text="Проверить релиз",
            schedule_type="once",
            start_at=start_at,
            timezone_name="Asia/Yekaterinburg",
        )
    )

    assert result == ReminderPreviewResponse(
        reminder_text="Проверить релиз",
        schedule_type="once",
        start_at=start_at,
        timezone_name="Asia/Yekaterinburg",
        is_repeating=False,
        period=None,
    )


def test_build_reminder_preview_response_for_yearly_date_reminder() -> None:
    start_at = datetime.fromisoformat("2099-08-14T09:00:00+05:00")

    result = build_reminder_preview_response(
        ReminderCreateData(
            reminder_text="Поздравить с днём рождения",
            schedule_type="yearly_date",
            start_at=start_at,
            timezone_name="Asia/Yekaterinburg",
        )
    )

    assert result == ReminderPreviewResponse(
        reminder_text="Поздравить с днём рождения",
        schedule_type="yearly_date",
        start_at=start_at,
        timezone_name="Asia/Yekaterinburg",
        is_repeating=True,
        period="каждый год 14 августа",
    )


def test_build_reminder_period_for_once_reminder() -> None:
    assert build_reminder_period(schedule_type="once") == "один раз"


def test_build_reminder_period_for_repeating_reminder() -> None:
    assert (
        build_reminder_period(
            schedule_type="every_days",
            interval_days=3,
        )
        == "раз в 3 дня"
    )


def test_build_reminder_period_for_yearly_date_reminder() -> None:
    assert (
        build_reminder_period(
            schedule_type="yearly_date",
            start_at=datetime(2099, 8, 14, 9, 0),
        )
        == "каждый год 14 августа"
    )
