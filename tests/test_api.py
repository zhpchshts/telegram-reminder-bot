from datetime import datetime

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app import api as api_module
from app.api import (
    app,
    configure_cors,
    create_tma_reminder,
    delete_tma_reminder,
    get_tma_bootstrap,
    get_tma_reminders,
    health,
    preview_tma_reminder,
    update_tma_timezone,
    update_tma_reminder,
)
from app.api_models import (
    ChatTimezoneResponse,
    ChatTimezoneUpdateRequest,
    DeleteReminderResponse,
    ReminderCreateRequest,
    ReminderPreviewRequest,
    ReminderPreviewResponse,
    ReminderResponse,
    ReminderUpdateRequest,
    TmaBootstrapResponse,
    TmaContextResponse,
    build_reminder_form_options_response,
)
from app.reminder_models import ReminderCreateData, ReminderReadData

TEST_DELIVERY_TRACKING_STARTED_AT = datetime.fromisoformat("2026-07-01T00:00:00+00:00")

BOT = object()


class FakeTelegramInitData:
    auth_date = 1_700_000_000
    user = {
        "id": 123,
        "first_name": "Eugene",
    }
    chat = {
        "id": 100,
        "type": "group",
        "title": "Home",
    }
    chat_type = "group"
    start_param = "chat_100"


def test_health_returns_minimal_public_status() -> None:
    assert health() == {"status": "ok"}


def test_configure_cors_skips_empty_origins() -> None:
    fastapi_app = FastAPI()

    configure_cors(fastapi_app, [])

    assert fastapi_app.user_middleware == []


def test_configure_cors_adds_cors_middleware() -> None:
    fastapi_app = FastAPI()

    configure_cors(
        fastapi_app,
        ["https://example.com", "https://tma.example.com"],
    )

    assert len(fastapi_app.user_middleware) == 1

    middleware = fastapi_app.user_middleware[0]

    assert middleware.cls is CORSMiddleware
    assert middleware.kwargs["allow_origins"] == [
        "https://example.com",
        "https://tma.example.com",
    ]
    assert middleware.kwargs["allow_credentials"] is True
    assert middleware.kwargs["allow_methods"] == ["*"]
    assert middleware.kwargs["allow_headers"] == ["*"]


def test_get_tma_bootstrap_returns_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_at = datetime(2099, 6, 10, 12, 12)
    requested_timezone_chat_ids: list[int] = []
    requested_reminder_chat_ids: list[int] = []

    def fake_get_chat_timezone_name(chat_id: int) -> str:
        requested_timezone_chat_ids.append(chat_id)
        return "Asia/Yekaterinburg"

    def fake_list_active_reminders_for_chat(chat_id: int) -> list[ReminderReadData]:
        requested_reminder_chat_ids.append(chat_id)
        return [
            ReminderReadData(
                id=42,
                chat_id=100,
                reminder_text="Проверить релиз",
                schedule_type="every_days",
                start_at=start_at,
                timezone_name="Asia/Yekaterinburg",
                delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
                interval_days=3,
            )
        ]

    monkeypatch.setattr(
        api_module,
        "get_chat_timezone_name",
        fake_get_chat_timezone_name,
    )
    monkeypatch.setattr(
        api_module,
        "list_active_reminders_for_chat",
        fake_list_active_reminders_for_chat,
    )

    result = get_tma_bootstrap(
        init_data=FakeTelegramInitData(),
        tma_chat=FakeTelegramInitData.chat,
        chat_id=100,
    )

    assert requested_timezone_chat_ids == [100]
    assert requested_reminder_chat_ids == [100]
    assert isinstance(result, TmaBootstrapResponse)
    assert result.context == TmaContextResponse(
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
    assert [option.value for option in result.reminder_options.schedule_types] == [
        "once",
        "yearly_date",
        "every_hours",
        "every_days",
        "every_week",
        "monthly_weekday",
        "monthly_day",
    ]
    assert result.active_reminders == [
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
    ]


def test_get_tma_reminders_returns_response_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_at = datetime(2099, 6, 10, 12, 12)
    requested_chat_ids: list[int] = []

    def fake_list_active_reminders_for_chat(chat_id: int) -> list[ReminderReadData]:
        requested_chat_ids.append(chat_id)
        return [
            ReminderReadData(
                id=42,
                chat_id=100,
                reminder_text="Проверить релиз",
                schedule_type="every_days",
                start_at=start_at,
                timezone_name="Asia/Yekaterinburg",
                delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
                interval_days=3,
            )
        ]

    monkeypatch.setattr(
        api_module,
        "list_active_reminders_for_chat",
        fake_list_active_reminders_for_chat,
    )

    result = get_tma_reminders(chat_id=100)

    assert requested_chat_ids == [100]
    assert result == [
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
    ]


def test_preview_tma_reminder_returns_normalized_preview() -> None:
    result = preview_tma_reminder(
        request=ReminderPreviewRequest(
            reminder_text="Проверить релиз",
            schedule_type="every_days",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            interval_days=3,
        ),
        _chat_id=100,
    )

    assert result == ReminderPreviewResponse(
        reminder_text="Проверить релиз",
        schedule_type="every_days",
        start_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        is_repeating=True,
        period="раз в 3 дня",
        next_run_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
    )


def test_preview_tma_reminder_accepts_weekly_weekday_value_from_form_options() -> None:
    options = build_reminder_form_options_response()
    thursday = next(
        weekday for weekday in options.weekdays if weekday.label == "Четверг"
    )

    result = preview_tma_reminder(
        request=ReminderPreviewRequest(
            reminder_text="Проверить фильтры",
            schedule_type="every_week",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            interval_weeks=1,
            day_of_week=thursday.value,
        ),
        _chat_id=100,
    )

    assert result.schedule_type == "every_week"
    assert result.start_at == datetime.fromisoformat("2099-06-11T12:12:00+05:00")
    assert result.period is not None
    assert "четвер" in result.period


def test_preview_tma_reminder_accepts_monthly_weekday_value_from_form_options() -> None:
    options = build_reminder_form_options_response()
    thursday = next(
        weekday for weekday in options.weekdays if weekday.label == "Четверг"
    )

    result = preview_tma_reminder(
        request=ReminderPreviewRequest(
            reminder_text="Проверить фильтры",
            schedule_type="monthly_weekday",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            month_week_number=3,
            day_of_week=thursday.value,
        ),
        _chat_id=100,
    )

    assert result.schedule_type == "monthly_weekday"
    assert result.start_at == datetime.fromisoformat("2099-06-18T12:12:00+05:00")
    assert result.period is not None
    assert result.period == "в третий четверг каждого месяца"


def test_preview_tma_reminder_normalizes_monthly_day_start_at() -> None:
    result = preview_tma_reminder(
        request=ReminderPreviewRequest(
            reminder_text="Проверить фильтры",
            schedule_type="monthly_day",
            start_at=datetime(2099, 6, 16, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            month_day=23,
        ),
        _chat_id=100,
    )

    assert result.schedule_type == "monthly_day"
    assert result.start_at == datetime.fromisoformat("2099-06-23T12:12:00+05:00")
    assert result.period is not None
    assert "23" in result.period


def test_preview_tma_reminder_normalizes_last_month_day_start_at() -> None:
    result = preview_tma_reminder(
        request=ReminderPreviewRequest(
            reminder_text="Закрыть месяц",
            schedule_type="monthly_day",
            start_at=datetime(2099, 2, 16, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            month_day=0,
        ),
        _chat_id=100,
    )

    assert result.start_at == datetime.fromisoformat("2099-02-28T12:12:00+05:00")
    assert result.period == "в последний день каждого месяца"


def test_preview_tma_reminder_normalizes_monthly_weekday_to_next_month() -> None:
    options = build_reminder_form_options_response()
    friday = next(weekday for weekday in options.weekdays if weekday.label == "Пятница")

    result = preview_tma_reminder(
        request=ReminderPreviewRequest(
            reminder_text="Проверить фильтры",
            schedule_type="monthly_weekday",
            start_at=datetime(2099, 6, 16, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            month_week_number=2,
            day_of_week=friday.value,
        ),
        _chat_id=100,
    )

    assert result.schedule_type == "monthly_weekday"
    assert result.start_at == datetime.fromisoformat("2099-07-10T12:12:00+05:00")
    assert result.period is not None
    assert result.period == "во вторую пятницу каждого месяца"


def test_create_tma_reminder_returns_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, object]] = []

    def fake_create_scheduled_reminder(
        *,
        bot: object,
        chat_id: int,
        data: ReminderCreateData,
    ) -> int:
        captured_calls.append(
            {
                "bot": bot,
                "chat_id": chat_id,
                "data": data,
            }
        )
        return 42

    monkeypatch.setattr(
        api_module,
        "create_scheduled_reminder",
        fake_create_scheduled_reminder,
    )

    result = create_tma_reminder(
        chat_id=100,
        request=ReminderCreateRequest(
            reminder_text="Проверить релиз",
            schedule_type="every_days",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            interval_days=3,
        ),
        bot=BOT,
    )

    expected_data = ReminderCreateData(
        reminder_text="Проверить релиз",
        schedule_type="every_days",
        start_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        interval_days=3,
    )

    assert captured_calls == [
        {
            "bot": BOT,
            "chat_id": 100,
            "data": expected_data,
        }
    ]
    assert result == ReminderResponse(
        id=42,
        chat_id=100,
        reminder_text="Проверить релиз",
        schedule_type="every_days",
        start_at=expected_data.start_at,
        timezone_name="Asia/Yekaterinburg",
        is_repeating=True,
        period="раз в 3 дня",
        interval_days=3,
    )


def test_create_tma_reminder_accepts_monthly_weekday_value_from_form_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, object]] = []

    def fake_create_scheduled_reminder(
        *,
        bot: object,
        chat_id: int,
        data: ReminderCreateData,
    ) -> int:
        captured_calls.append(
            {
                "bot": bot,
                "chat_id": chat_id,
                "data": data,
            }
        )
        return 42

    monkeypatch.setattr(
        api_module,
        "create_scheduled_reminder",
        fake_create_scheduled_reminder,
    )

    options = build_reminder_form_options_response()
    thursday = next(
        weekday for weekday in options.weekdays if weekday.label == "Четверг"
    )

    result = create_tma_reminder(
        chat_id=100,
        request=ReminderCreateRequest(
            reminder_text="Проверить фильтры",
            schedule_type="monthly_weekday",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            month_week_number=3,
            day_of_week=thursday.value,
        ),
        bot=BOT,
    )

    expected_data = ReminderCreateData(
        reminder_text="Проверить фильтры",
        schedule_type="monthly_weekday",
        start_at=datetime.fromisoformat("2099-06-18T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        month_week_number=3,
        day_of_week=thursday.value,
    )

    assert captured_calls == [
        {
            "bot": BOT,
            "chat_id": 100,
            "data": expected_data,
        }
    ]
    assert result.id == 42
    assert result.schedule_type == "monthly_weekday"
    assert result.day_of_week == thursday.value
    assert result.month_week_number == 3


def test_update_tma_reminder_returns_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, object]] = []
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Исходное напоминание",
        schedule_type="every_days",
        start_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
    )

    def fake_get_active_reminder_for_chat(
        *,
        reminder_id: int,
        chat_id: int,
    ) -> ReminderReadData | None:
        if reminder_id != current_reminder.id or chat_id != current_reminder.chat_id:
            return None

        return current_reminder

    def fake_update_active_reminder_for_chat(
        *,
        bot: object,
        reminder_id: int,
        chat_id: int,
        data: ReminderCreateData,
        expected_revision: int,
    ) -> ReminderReadData:
        captured_calls.append(
            {
                "bot": bot,
                "reminder_id": reminder_id,
                "chat_id": chat_id,
                "data": data,
                "expected_revision": expected_revision,
            }
        )
        return ReminderReadData(
            id=reminder_id,
            chat_id=chat_id,
            reminder_text=data.reminder_text,
            reminder_kind=data.reminder_kind,
            schedule_type=data.schedule_type,
            start_at=data.start_at,
            timezone_name=data.timezone_name,
            delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
            interval_days=data.interval_days,
            interval_weeks=data.interval_weeks,
            day_of_week=data.day_of_week,
            month_week_number=data.month_week_number,
            month_day=data.month_day,
        )

    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        fake_get_active_reminder_for_chat,
    )
    monkeypatch.setattr(
        api_module,
        "update_active_reminder_for_chat",
        fake_update_active_reminder_for_chat,
    )

    result = update_tma_reminder(
        reminder_id=42,
        chat_id=100,
        request=ReminderUpdateRequest(
            reminder_text="Обновлённое напоминание",
            schedule_type="every_days",
            start_at=datetime(2099, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            interval_days=3,
            expected_revision=1,
        ),
        bot=BOT,
    )

    expected_data = ReminderCreateData(
        reminder_text="Обновлённое напоминание",
        schedule_type="every_days",
        start_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        interval_days=3,
    )
    assert captured_calls == [
        {
            "bot": BOT,
            "reminder_id": 42,
            "chat_id": 100,
            "data": expected_data,
            "expected_revision": 1,
        }
    ]
    assert result == ReminderResponse(
        id=42,
        chat_id=100,
        reminder_text="Обновлённое напоминание",
        schedule_type="every_days",
        start_at=expected_data.start_at,
        timezone_name="Asia/Yekaterinburg",
        is_repeating=True,
        period="раз в 3 дня",
        interval_days=3,
    )


def test_update_tma_timezone_returns_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, object]] = []

    def fake_set_chat_timezone_for_chat(
        *,
        chat_id: int,
        timezone_name: str,
    ) -> bool:
        captured_calls.append(
            {
                "chat_id": chat_id,
                "timezone_name": timezone_name,
            }
        )
        return True

    monkeypatch.setattr(
        api_module,
        "set_chat_timezone_for_chat",
        fake_set_chat_timezone_for_chat,
    )

    result = update_tma_timezone(
        chat_id=100,
        request=ChatTimezoneUpdateRequest(timezone_name="Europe/Moscow"),
    )

    assert captured_calls == [
        {
            "chat_id": 100,
            "timezone_name": "Europe/Moscow",
        }
    ]
    assert result == ChatTimezoneResponse(
        chat_id=100,
        timezone_name="Europe/Moscow",
    )


def test_delete_tma_reminder_returns_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, int]] = []

    def fake_delete_active_reminder_for_chat(
        *,
        reminder_id: int,
        chat_id: int,
        expected_revision: int,
    ) -> bool:
        captured_calls.append(
            {
                "reminder_id": reminder_id,
                "chat_id": chat_id,
                "expected_revision": expected_revision,
            }
        )
        return True

    monkeypatch.setattr(
        api_module,
        "delete_active_reminder_for_chat",
        fake_delete_active_reminder_for_chat,
    )

    result = delete_tma_reminder(
        chat_id=100,
        reminder_id=42,
        expected_revision=1,
    )

    assert captured_calls == [
        {
            "reminder_id": 42,
            "chat_id": 100,
            "expected_revision": 1,
        }
    ]
    assert result == DeleteReminderResponse(
        id=42,
        chat_id=100,
        deleted=True,
    )


def test_api_registers_only_canonical_tma_routes() -> None:
    api_routes = {
        (method, route.path)
        for route in app.routes
        if route.path.startswith("/api/")
        for method in route.methods or set()
    }

    assert api_routes == {
        ("GET", "/api/tma/bootstrap"),
        ("POST", "/api/tma/reminder-preview"),
        ("GET", "/api/tma/reminders"),
        ("POST", "/api/tma/reminders"),
        ("PUT", "/api/tma/reminders/{reminder_id}"),
        ("DELETE", "/api/tma/reminders/{reminder_id}"),
        ("PUT", "/api/tma/timezone"),
    }


def test_update_tma_repeating_reminder_allows_past_unchanged_start_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    past_start_at = api_module.normalize_start_at(
        datetime(2000, 6, 10, 12, 12),
        "Asia/Yekaterinburg",
    )
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Исходное напоминание",
        schedule_type="every_days",
        start_at=past_start_at,
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
    )
    captured_data: list[ReminderCreateData] = []

    def fake_get_active_reminder_for_chat(
        *,
        reminder_id: int,
        chat_id: int,
    ) -> ReminderReadData | None:
        if reminder_id != current_reminder.id or chat_id != current_reminder.chat_id:
            return None

        return current_reminder

    def fake_update_active_reminder_for_chat(
        *,
        bot: object,
        reminder_id: int,
        chat_id: int,
        data: ReminderCreateData,
        expected_revision: int,
    ) -> ReminderReadData:
        captured_data.append(data)
        return ReminderReadData(
            id=reminder_id,
            chat_id=chat_id,
            reminder_text=data.reminder_text,
            reminder_kind=data.reminder_kind,
            schedule_type=data.schedule_type,
            start_at=data.start_at,
            timezone_name=data.timezone_name,
            delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
            interval_days=data.interval_days,
        )

    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        fake_get_active_reminder_for_chat,
    )
    monkeypatch.setattr(
        api_module,
        "update_active_reminder_for_chat",
        fake_update_active_reminder_for_chat,
    )

    result = update_tma_reminder(
        reminder_id=42,
        chat_id=100,
        request=ReminderUpdateRequest(
            reminder_text="Обновлённое напоминание",
            schedule_type="every_days",
            start_at=datetime(2000, 6, 10, 12, 12),
            timezone_name="Asia/Yekaterinburg",
            interval_days=7,
            expected_revision=1,
        ),
        bot=BOT,
    )

    assert captured_data == [
        ReminderCreateData(
            reminder_text="Обновлённое напоминание",
            schedule_type="every_days",
            start_at=past_start_at,
            timezone_name="Asia/Yekaterinburg",
            interval_days=7,
        )
    ]
    assert result.reminder_text == "Обновлённое напоминание"
    assert result.start_at == past_start_at
    assert result.interval_days == 7


def test_update_tma_once_reminder_rejects_past_start_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Исходное напоминание",
        schedule_type="once",
        start_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
    )

    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **_kwargs: current_reminder,
    )

    with pytest.raises(HTTPException) as error:
        update_tma_reminder(
            reminder_id=42,
            chat_id=100,
            request=ReminderUpdateRequest(
                reminder_text="Обновлённое напоминание",
                schedule_type="once",
                start_at=datetime(2000, 6, 10, 12, 12),
                timezone_name="Asia/Yekaterinburg",
                expected_revision=1,
            ),
            bot=BOT,
        )

    assert error.value.status_code == 400
    assert error.value.detail == "start_at must be in the future."


@pytest.mark.parametrize(
    ("reminder_request", "expected_detail"),
    [
        (
            ReminderCreateRequest(
                reminder_text="Напоминание",
                reminder_kind="weather",
                schedule_type="every_days",
                start_at=datetime.fromisoformat(
                    "2099-06-10T12:12:00+05:00",
                ),
                timezone_name="Asia/Yekaterinburg",
                interval_days=3,
            ),
            "reminder_kind cannot be changed.",
        ),
        (
            ReminderCreateRequest(
                reminder_text="Напоминание",
                schedule_type="once",
                start_at=datetime.fromisoformat(
                    "2099-06-10T12:12:00+05:00",
                ),
                timezone_name="Asia/Yekaterinburg",
            ),
            "schedule_type cannot be changed.",
        ),
    ],
)
def test_validate_reminder_update_data_rejects_changed_kind_or_schedule_type(
    reminder_request: ReminderCreateRequest,
    expected_detail: str,
) -> None:
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Напоминание",
        schedule_type="every_days",
        start_at=datetime.fromisoformat("2099-06-10T12:12:00+05:00"),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
    )

    with pytest.raises(HTTPException) as error:
        api_module.validate_reminder_update_data(
            current_reminder=current_reminder,
            request=reminder_request,
        )

    assert error.value.status_code == 400
    assert error.value.detail == expected_detail
