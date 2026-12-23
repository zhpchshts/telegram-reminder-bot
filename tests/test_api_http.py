import asyncio
from collections.abc import Iterator
from datetime import datetime
import json
from time import time
from urllib.parse import urlencode
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import State

from app import api as api_module
from app import api_auth as api_auth_module
from app import database as database_module
from app import reminder_service as reminder_service_module
from app import scheduler as scheduler_module
from app.api import app
from app.api_auth import TMA_INIT_DATA_HEADER
from app.constants import REMINDER_KIND_TEXT
from app.reminder_models import ReminderReadData
from app.reminder_service import (
    ReminderIdempotencyConflictError,
    ReminderIdempotencyPendingError,
    ReminderRevisionConflictError,
    ReminderSchedulingError,
)
from app.tma_auth import calculate_init_data_hash
from app.tma_launch import create_tma_launch_token

BOT_TOKEN = "123456789:test-token"
TEST_DELIVERY_TRACKING_STARTED_AT = datetime.fromisoformat("2026-07-01T00:00:00+00:00")


def build_launch_token_for_chat(chat_id: int) -> str:
    return create_tma_launch_token(
        chat_id=chat_id,
        chat_type="group",
        chat_title="Home",
        secret=BOT_TOKEN,
        now=1_700_000_000,
        max_age_seconds=1_000_000_000,
    )


def build_signed_init_data_for_chat(chat_id: int) -> str:
    fields = {
        "auth_date": str(int(time())),
        "query_id": "AAEAAAE",
        "user": json.dumps(
            {
                "id": 123,
                "first_name": "Eugene",
            },
            separators=(",", ":"),
        ),
        "chat": json.dumps(
            {
                "id": chat_id,
                "type": "group",
                "title": "Home",
            },
            separators=(",", ":"),
        ),
        "chat_type": "group",
        "start_param": build_launch_token_for_chat(chat_id),
    }
    fields["hash"] = calculate_init_data_hash(
        fields,
        bot_token=BOT_TOKEN,
    )

    return urlencode(fields)


def expected_reminder_options_response() -> dict[str, object]:
    return {
        "schedule_types": [
            {
                "value": "once",
                "label": "Один раз",
                "required_fields": [],
            },
            {
                "value": "yearly_date",
                "label": "Каждый год",
                "required_fields": [],
            },
            {
                "value": "every_hours",
                "label": "Интервал в часах",
                "required_fields": ["interval_hours"],
            },
            {
                "value": "every_days",
                "label": "Интервал в днях",
                "required_fields": ["interval_days"],
            },
            {
                "value": "every_week",
                "label": "Интервал в неделях",
                "required_fields": ["interval_weeks", "day_of_week"],
            },
            {
                "value": "monthly_weekday",
                "label": "Месяц · день недели",
                "required_fields": ["month_week_number", "day_of_week"],
            },
            {
                "value": "monthly_day",
                "label": "Месяц · число",
                "required_fields": ["month_day"],
            },
        ],
        "weekdays": [
            {"value": "MON", "label": "Понедельник"},
            {"value": "TUE", "label": "Вторник"},
            {"value": "WED", "label": "Среда"},
            {"value": "THU", "label": "Четверг"},
            {"value": "FRI", "label": "Пятница"},
            {"value": "SAT", "label": "Суббота"},
            {"value": "SUN", "label": "Воскресенье"},
        ],
        "month_week_numbers": [1, 2, 3, 4, 5],
        "month_days": [*range(1, 32), 0],
        "completion_repeat_intervals": [
            {"value": 15, "label": "15 минут"},
            {"value": 30, "label": "30 минут"},
            {"value": 60, "label": "1 час"},
            {"value": 120, "label": "2 часа"},
            {"value": 240, "label": "4 часа"},
            {"value": 480, "label": "8 часов"},
            {"value": 720, "label": "12 часов"},
            {"value": 1440, "label": "24 часа"},
        ],
        "completion_reminder_text_max_length": 500,
        "reminder_text_max_length": 500,
        "weather_reminder_text_max_length": 600,
        "weather_location_max_length": 100,
        "weather_location_max_count": 5,
    }


@pytest.fixture(autouse=True)
def isolate_api_application() -> Iterator[None]:
    previous_state = app.state
    previous_overrides = app.dependency_overrides
    previous_routes = app.router.routes.copy()
    app.state = State()
    app.dependency_overrides = {}

    try:
        yield
    finally:
        app.state = previous_state
        app.dependency_overrides = previous_overrides
        app.router.routes[:] = previous_routes


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def authenticated_client(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    monkeypatch.setattr(api_auth_module, "BOT_TOKEN", BOT_TOKEN)
    return client


def test_health_endpoint_returns_minimal_public_status(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_endpoint_supports_head(
    client: TestClient,
) -> None:
    response = client.head("/health")

    assert response.status_code == 200
    assert response.content == b""


@pytest.mark.parametrize(
    "unready_component", ["bot", "scheduler", "scheduler_stopped", "restoration"]
)
def test_readiness_endpoint_rejects_unprepared_runtime(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    unready_component: str,
) -> None:
    app.state.bot = object()
    app.state.scheduler = SimpleNamespace(running=True, get_job=lambda job_id: object())
    app.state.reminders_restored = True
    schema_checks = []
    monkeypatch.setattr(
        api_module,
        "check_required_database_schema",
        lambda: schema_checks.append(True),
    )
    if unready_component in {"bot", "scheduler"}:
        setattr(app.state, unready_component, None)
    elif unready_component == "scheduler_stopped":
        app.state.scheduler.running = False
    else:
        app.state.reminders_restored = False

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Service is not ready."}
    assert schema_checks == []


def test_readiness_endpoint_checks_runtime_and_database(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema_checks = []

    app.state.bot = object()
    app.state.scheduler = SimpleNamespace(
        running=True,
        get_job=lambda job_id: object(),
    )
    app.state.reminders_restored = True
    monkeypatch.setattr(
        api_module,
        "check_required_database_schema",
        lambda: schema_checks.append(True),
    )

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    assert schema_checks == [True]


@pytest.mark.parametrize(
    "missing_table",
    (
        "reminders",
        "chat_settings",
        "reminder_completion_occurrences",
        "reminder_delivery_occurrences",
    ),
)
def test_readiness_endpoint_rejects_database_without_required_schema(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    missing_table: str,
) -> None:
    def fail_schema_check() -> None:
        raise api_module.sqlite3.OperationalError(f"no such table: {missing_table}")

    app.state.bot = object()
    app.state.scheduler = SimpleNamespace(
        running=True,
        get_job=lambda job_id: object(),
    )
    app.state.reminders_restored = True
    monkeypatch.setattr(
        api_module,
        "check_required_database_schema",
        fail_schema_check,
    )

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Service is not ready."}


@pytest.mark.parametrize(
    "get_job", [lambda job_id: None, pytest.param(None, id="error")]
)
def test_readiness_endpoint_rejects_missing_or_unreadable_required_jobs(
    client: TestClient,
    get_job,
) -> None:
    if get_job is None:

        def get_job(job_id: str):
            raise RuntimeError("scheduler job store is unavailable")

    app.state.bot = object()
    app.state.scheduler = SimpleNamespace(running=True, get_job=get_job)
    app.state.reminders_restored = True

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Service is not ready."}


def test_tma_static_index_is_served(client: TestClient) -> None:
    response = client.get("/tma/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Напоминания" in response.text
    assert "./app.js" in response.text


def test_tma_bootstrap_endpoint_requires_tma_auth_without_dependency_override() -> None:
    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides.clear()

    try:
        with TestClient(app) as test_client:
            response = test_client.get("/api/tma/bootstrap")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Telegram init data is required.",
    }


def test_tma_reminder_preview_endpoint_requires_tma_auth_without_dependency_override() -> (
    None
):
    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides.clear()

    try:
        with TestClient(app) as test_client:
            response = test_client.post(
                "/api/tma/reminder-preview",
                json=build_create_reminder_request(),
            )
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Telegram init data is required.",
    }


def test_tma_reminders_endpoint_requires_tma_auth_without_dependency_override() -> None:
    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides.clear()

    try:
        with TestClient(app) as test_client:
            response = test_client.get("/api/tma/reminders")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Telegram init data is required.",
    }


@pytest.mark.parametrize(
    ("method", "path", "json_body"),
    [
        (
            "post",
            "/api/tma/reminders",
            {
                "reminder_text": "Проверить релиз",
                "schedule_type": "every_days",
                "start_at": "2099-06-10T12:12:00",
                "timezone_name": "Asia/Yekaterinburg",
                "interval_days": 3,
            },
        ),
        (
            "put",
            "/api/tma/timezone",
            {
                "timezone_name": "Europe/Moscow",
            },
        ),
        (
            "put",
            "/api/tma/reminders/42",
            {
                "reminder_text": "Проверить релиз",
                "schedule_type": "every_days",
                "start_at": "2099-06-10T12:12:00",
                "timezone_name": "Asia/Yekaterinburg",
                "interval_days": 3,
            },
        ),
        (
            "delete",
            "/api/tma/reminders/42",
            None,
        ),
    ],
)
def test_tma_scoped_write_endpoints_require_tma_auth_without_dependency_override(
    method: str,
    path: str,
    json_body: dict[str, object] | None,
) -> None:
    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides.clear()

    request_kwargs = {}
    if json_body is not None:
        request_kwargs["json"] = json_body

    try:
        with TestClient(app) as test_client:
            response = getattr(test_client, method)(path, **request_kwargs)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Telegram init data is required.",
    }


def test_api_success_response_disables_private_cache(
    authenticated_client: TestClient,
) -> None:
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert TMA_INIT_DATA_HEADER.casefold() in {
        value.strip().casefold() for value in response.headers["vary"].split(",")
    }


def test_tma_bootstrap_endpoint_accepts_valid_tma_init_data(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
                reminder_kind=REMINDER_KIND_TEXT,
                delete_after_two_days=True,
                schedule_type="every_days",
                start_at=datetime(2099, 6, 10, 12, 12),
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

    response = authenticated_client.get(
        "/api/tma/bootstrap",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
    )

    assert response.status_code == 200
    assert requested_timezone_chat_ids == [100]
    assert requested_reminder_chat_ids == [100]

    response_json = response.json()

    assert response_json["context"] == {
        "auth_date": response_json["context"]["auth_date"],
        "user": {
            "id": 123,
            "first_name": "Eugene",
        },
        "chat": {
            "id": 100,
            "type": "group",
            "title": "Home",
        },
        "chat_id": 100,
        "timezone_name": "Asia/Yekaterinburg",
        "chat_type": "group",
        "start_param": build_launch_token_for_chat(100),
    }
    assert response_json["reminder_options"] == expected_reminder_options_response()
    assert response_json["active_reminders"] == [
        {
            "id": 42,
            "chat_id": 100,
            "reminder_text": "Проверить релиз",
            "reminder_kind": REMINDER_KIND_TEXT,
            "delete_after_two_days": True,
            "requires_completion": False,
            "repeat_interval_minutes": None,
            "awaiting_completion": False,
            "schedule_type": "every_days",
            "start_at": "2099-06-10T12:12:00",
            "timezone_name": "Asia/Yekaterinburg",
            "is_repeating": True,
            "period": "раз в 3 дня",
            "interval_days": 3,
            "interval_weeks": None,
            "day_of_week": None,
            "month_week_number": None,
            "month_day": None,
            "revision": 1,
        }
    ]


def test_tma_reminder_preview_endpoint_accepts_valid_tma_init_data(
    authenticated_client: TestClient,
) -> None:
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 200
    assert response.json() == {
        "reminder_text": "Проверить релиз",
        "reminder_kind": REMINDER_KIND_TEXT,
        "delete_after_two_days": False,
        "requires_completion": False,
        "repeat_interval_minutes": None,
        "schedule_type": "every_days",
        "start_at": "2099-06-10T12:12:00+05:00",
        "next_run_at": "2099-06-10T12:12:00+05:00",
        "timezone_name": "Asia/Yekaterinburg",
        "is_repeating": True,
        "period": "раз в 3 дня",
    }


def test_tma_reminder_preview_endpoint_rejects_invalid_schedule_data(
    authenticated_client: TestClient,
) -> None:
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(
            interval_days=None,
        ),
    )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "interval_days must be greater than or equal to 1.",
    }


def build_create_reminder_request(
    *,
    reminder_text: str = "Проверить релиз",
    reminder_kind: str = REMINDER_KIND_TEXT,
    delete_after_two_days: bool = False,
    requires_completion: bool = False,
    repeat_interval_minutes: int | None = None,
    schedule_type: str = "every_days",
    start_at: str = "2099-06-10T12:12:00",
    timezone_name: str = "Asia/Yekaterinburg",
    interval_days: int | None = 3,
    expected_revision: int | None = None,
) -> dict[str, object]:
    request: dict[str, object] = {
        "reminder_text": reminder_text,
        "reminder_kind": reminder_kind,
        "delete_after_two_days": delete_after_two_days,
        "requires_completion": requires_completion,
        "repeat_interval_minutes": repeat_interval_minutes,
        "schedule_type": schedule_type,
        "start_at": start_at,
        "timezone_name": timezone_name,
        "interval_days": interval_days,
    }
    if expected_revision is not None:
        request["expected_revision"] = expected_revision
    return request


def test_hourly_reminder_preview_create_replay_and_edit(
    authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_module.init_db()
    app.state.bot = object()
    jobs = {}

    def register_job(func, *, trigger, id, name, **kwargs):
        jobs[id] = SimpleNamespace(
            name=name,
            next_run_time=trigger.get_next_fire_time(
                None, datetime.fromisoformat("2099-06-01T00:00:00Z")
            ),
        )

    scheduler = SimpleNamespace(add_job=register_job, get_job=jobs.get)
    monkeypatch.setattr(scheduler_module, "scheduler", scheduler)
    monkeypatch.setattr(reminder_service_module, "scheduler", scheduler)
    headers = {TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)}
    create_headers = {**headers, "Idempotency-Key": "hourly-test"}
    payload = {
        **build_create_reminder_request(
            schedule_type="every_hours",
            interval_days=None,
            start_at="2099-06-10T08:15:00",
        ),
        "interval_hours": 4,
        "window_end": "20:15",
    }
    preview = authenticated_client.post(
        "/api/tma/reminder-preview", headers=headers, json=payload
    )
    assert preview.status_code == 200
    assert preview.json()["next_run_at"] == "2099-06-10T08:15:00+05:00"
    assert preview.json()["period"] == "раз в 4 часа с 08:15 до 20:15"

    path = "/api/tma/reminders"
    created = authenticated_client.post(path, headers=create_headers, json=payload)
    assert created.status_code == 201
    result = created.json()
    assert "window_start" not in result
    for key in ("interval_hours", "window_end"):
        assert result[key] == payload[key]
    assert result["next_run_at"] == preview.json()["next_run_at"]
    assert result["period"] == preview.json()["period"]
    assert (
        authenticated_client.post(path, headers=create_headers, json=payload).json()
        == result
    )
    for change in (
        {"interval_hours": 5},
        {"window_end": "20:16"},
        {"start_at": "2099-06-10T08:00:00"},
    ):
        conflict = authenticated_client.post(
            path, headers=create_headers, json={**payload, **change}
        )
        assert conflict.status_code == 409
    assert authenticated_client.get(path, headers=headers).json() == [result]

    edit = {
        **payload,
        "interval_hours": 5,
        "window_end": None,
        "start_at": "2099-06-20T10:10:00",
        "expected_revision": 1,
    }
    updated = authenticated_client.put(
        f"{path}/{result['id']}", headers=headers, json=edit
    )
    assert updated.status_code == 200
    saved = updated.json()
    assert saved["revision"] == 2
    assert saved["start_at"] == saved["next_run_at"] == "2099-06-20T10:10:00+05:00"
    assert saved["period"] == "раз в 5 часов"
    assert "window_start" not in saved
    assert saved["window_end"] is None
    assert authenticated_client.get(path, headers=headers).json() == [saved]


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"interval_hours": None}, 400),
        ({"interval_hours": 0}, 422),
        ({"interval_hours": 24}, 422),
        ({"interval_hours": 876001}, 422),
        ({"interval_hours": 1.5}, 422),
        ({"interval_hours": True}, 422),
        ({"interval_hours": "4"}, 422),
        ({"window_start": "08:00"}, 422),
        ({"window_start": "08:00", "window_end": "18:00"}, 422),
        ({"window_end": "8:00"}, 400),
        ({"window_end": "15:60"}, 400),
        ({"window_end": "24:00"}, 400),
        ({"window_end": "12:12"}, 400),
        ({"window_end": "08:00"}, 400),
        ({"start_at": "2001-01-01T23:59:00"}, 400),
        ({"start_at": "2099-06-10T12:12:01", "window_end": "18:00"}, 422),
        ({"start_at": "9999-12-31T23:55:00", "timezone_name": "America/New_York"}, 400),
        ({"interval_days": 1}, 400),
        ({"schedule_type": "once"}, 400),
        (
            {
                "schedule_type": "every_days",
                "interval_days": 1,
                "interval_hours": None,
                "window_end": "18:00",
            },
            400,
        ),
    ],
)
def test_reject_invalid_hourly_schedule(authenticated_client, changes, status):
    payload = {
        **build_create_reminder_request(
            schedule_type="every_hours", interval_days=None
        ),
        "interval_hours": 4,
        **changes,
    }
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)},
        json=payload,
    )
    assert response.status_code == status


def test_hourly_seconds_are_rejected_on_create_and_schedule_changes(
    authenticated_client,
):
    database_module.init_db()
    app.state.bot = object()
    start = "2099-06-10T08:15:30+05:00"
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        start_at=datetime.fromisoformat(start),
        timezone="Asia/Yekaterinburg",
        interval_hours=4,
    )
    payload = {
        **build_create_reminder_request(
            schedule_type="every_hours", interval_days=None, start_at=start
        ),
        "interval_hours": 4,
    }
    headers = {TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)}
    path = "/api/tma/reminders"

    def assert_invalid_start(response):
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "start_at"]

    assert_invalid_start(authenticated_client.post(path, headers=headers, json=payload))
    assert_invalid_start(
        authenticated_client.post(
            "/api/tma/reminder-preview", headers=headers, json=payload
        )
    )
    for changes in (
        {"start_at": "2099-06-10T08:15:31+05:00"},
        {"start_at": "2099-06-10T08:15:30.000001+05:00"},
        {"interval_hours": 5},
        {"window_end": "20:00"},
        {"timezone_name": "UTC"},
    ):
        edit = {**payload, "expected_revision": 1, **changes}
        assert_invalid_start(
            authenticated_client.post(
                "/api/tma/reminder-preview",
                headers=headers,
                json={**edit, "reminder_id": reminder_id},
            )
        )
        assert_invalid_start(
            authenticated_client.put(
                f"{path}/{reminder_id}", headers=headers, json=edit
            )
        )
    [stored] = authenticated_client.get(path, headers=headers).json()
    assert stored["revision"] == 1
    assert stored["start_at"] == start


def test_get_tma_reminders_endpoint_accepts_valid_tma_init_data(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested_chat_ids: list[int] = []

    def fake_list_active_reminders_for_chat(chat_id: int) -> list[ReminderReadData]:
        requested_chat_ids.append(chat_id)
        return [
            ReminderReadData(
                id=42,
                chat_id=100,
                reminder_text="Проверить релиз",
                reminder_kind=REMINDER_KIND_TEXT,
                delete_after_two_days=True,
                schedule_type="every_days",
                start_at=datetime(2099, 6, 10, 12, 12),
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

    response = authenticated_client.get(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
    )

    assert response.status_code == 200
    assert requested_chat_ids == [100]
    assert response.json() == [
        {
            "id": 42,
            "chat_id": 100,
            "reminder_text": "Проверить релиз",
            "reminder_kind": REMINDER_KIND_TEXT,
            "delete_after_two_days": True,
            "requires_completion": False,
            "repeat_interval_minutes": None,
            "awaiting_completion": False,
            "schedule_type": "every_days",
            "start_at": "2099-06-10T12:12:00",
            "timezone_name": "Asia/Yekaterinburg",
            "is_repeating": True,
            "period": "раз в 3 дня",
            "interval_days": 3,
            "interval_weeks": None,
            "day_of_week": None,
            "month_week_number": None,
            "month_day": None,
            "revision": 1,
        }
    ]


@pytest.mark.parametrize(
    ("stored_sent_at", "expected_sent_at"),
    [(None, None), ("2026-07-02T10:04:00+05:00", "2026-07-02T05:04:00Z")],
)
def test_reminder_lists_expose_only_recorded_send_time(
    authenticated_client: TestClient,
    stored_sent_at: str | None,
    expected_sent_at: str | None,
) -> None:
    database_module.init_db()
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Заказать воду",
        schedule_type="every_days",
        interval_days=1,
        start_at=datetime.fromisoformat("2026-07-01T10:00:00+05:00"),
        timezone="Asia/Yekaterinburg",
    )
    with database_module.get_connection() as connection:
        connection.execute(
            """UPDATE reminders
               SET last_sent_at_utc = ?, last_handled_scheduled_for_utc = ?
               WHERE id = ?""",
            (stored_sent_at, "2026-07-02T05:00:00+00:00", reminder_id),
        )

    headers = {TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)}
    listing = authenticated_client.get("/api/tma/reminders", headers=headers)
    bootstrap = authenticated_client.get("/api/tma/bootstrap", headers=headers)

    assert listing.status_code == bootstrap.status_code == 200
    [reminder] = listing.json()
    assert reminder["id"] == reminder_id
    assert reminder.get("last_sent_at") == expected_sent_at
    assert bootstrap.json()["active_reminders"] == [reminder]


def test_create_tma_reminder_endpoint_accepts_valid_tma_init_data(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = object()
    app.state.bot = bot
    captured_calls: list[dict[str, object]] = []

    def fake_create_scheduled_reminder(
        *,
        bot,
        chat_id: int,
        data,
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
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: None,
    )

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(
            delete_after_two_days=True,
            requires_completion=True,
            repeat_interval_minutes=60,
        ),
    )

    assert response.status_code == 201
    assert len(captured_calls) == 1
    assert captured_calls[0]["bot"] is bot
    assert captured_calls[0]["chat_id"] == 100

    data = captured_calls[0]["data"]
    assert data.reminder_text == "Проверить релиз"
    assert data.reminder_kind == REMINDER_KIND_TEXT
    assert data.delete_after_two_days is True
    assert data.requires_completion is True
    assert data.repeat_interval_minutes == 60
    assert data.schedule_type == "every_days"
    assert data.timezone_name == "Asia/Yekaterinburg"
    assert data.interval_days == 3

    response_json = response.json()

    assert response_json["id"] == 42
    assert response_json["chat_id"] == 100
    assert response_json["reminder_text"] == "Проверить релиз"
    assert response_json["reminder_kind"] == REMINDER_KIND_TEXT
    assert response_json["delete_after_two_days"] is True
    assert response_json["requires_completion"] is True
    assert response_json["repeat_interval_minutes"] == 60
    assert response_json.get("last_sent_at") is None
    assert response_json["schedule_type"] == "every_days"
    assert response_json["start_at"].startswith("2099-06-10T12:12:00")
    assert response_json["timezone_name"] == "Asia/Yekaterinburg"
    assert response_json["is_repeating"] is True
    assert response_json["period"] == "раз в 3 дня"
    assert response_json["interval_days"] == 3
    assert response_json["interval_weeks"] is None
    assert response_json["day_of_week"] is None
    assert response_json["month_week_number"] is None
    assert response_json["month_day"] is None


def test_create_tma_reminder_forwards_idempotency_key(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()
    captured_keys: list[str] = []

    def fake_create_scheduled_reminder(
        *,
        bot,
        chat_id: int,
        data,
        idempotency_key: str,
    ) -> int:
        captured_keys.append(idempotency_key)
        return 42

    monkeypatch.setattr(
        api_module,
        "create_scheduled_reminder",
        fake_create_scheduled_reminder,
    )
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: None,
    )

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
            "Idempotency-Key": "request-12345678",
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 201
    assert captured_keys == ["request-12345678"]


def test_idempotent_create_after_first_fold_occurrence_only_replays_existing_key(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_module.init_db()
    app.state.bot = object()
    now = datetime.fromisoformat("2026-10-25T00:15:00+00:00")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(reminder_service_module, "datetime", Clock)
    monkeypatch.setattr(database_module, "datetime", Clock)
    scheduled_ids = []
    monkeypatch.setattr(
        reminder_service_module,
        "schedule_reminder",
        lambda **kwargs: scheduled_ids.append(kwargs["reminder_id"]),
    )
    headers = {
        TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        "Idempotency-Key": "first-fold-request",
    }
    payload = {
        "reminder_text": "Первое 02:30",
        "schedule_type": "once",
        "start_at": "2026-10-25T02:30",
        "timezone_name": "Europe/Berlin",
    }
    created = authenticated_client.post(
        "/api/tma/reminders", headers=headers, json=payload
    )
    assert created.status_code == 201
    reminder_id = created.json()["id"]

    # At the second 02:15 in Berlin, the selected first 02:30 is already past.
    now = datetime.fromisoformat("2026-10-25T01:15:00+00:00")
    replay = authenticated_client.post(
        "/api/tma/reminders", headers=headers, json=payload
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == reminder_id

    new_request = authenticated_client.post(
        "/api/tma/reminders",
        headers={**headers, "Idempotency-Key": "another-fold-request"},
        json=payload,
    )
    assert new_request.status_code == 400
    assert new_request.json() == {"detail": "start_at must be in the future."}
    active = database_module.get_active_reminders_for_chat(100)
    assert [row["id"] for row in active] == [reminder_id]
    assert scheduled_ids == [reminder_id]


def test_idempotent_create_response_uses_current_stored_revision(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()
    stored_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Изменено после создания",
        schedule_type="every_days",
        start_at=datetime(2099, 6, 11, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        last_sent_at_utc=datetime.fromisoformat("2099-06-11T07:12:03+00:00"),
        interval_days=2,
        revision=3,
    )
    monkeypatch.setattr(
        api_module,
        "create_scheduled_reminder",
        lambda **kwargs: 42,
    )
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: stored_reminder,
    )

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
            "Idempotency-Key": "request-12345678",
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 201
    assert response.json()["reminder_text"] == "Изменено после создания"
    assert response.json()["revision"] == 3
    assert response.json()["last_sent_at"] == "2099-06-11T07:12:03Z"


def test_create_tma_reminder_rejects_reused_key_for_different_payload(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()

    def fake_create_scheduled_reminder(**kwargs) -> int:
        raise ReminderIdempotencyConflictError("Ключ уже использован.")

    monkeypatch.setattr(
        api_module,
        "create_scheduled_reminder",
        fake_create_scheduled_reminder,
    )

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
            "Idempotency-Key": "request-12345678",
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Ключ уже использован."}


def test_create_tma_reminder_reports_idempotency_request_in_progress(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()

    def fake_create_scheduled_reminder(**kwargs) -> int:
        raise ReminderIdempotencyPendingError("Создание ещё выполняется.")

    monkeypatch.setattr(
        api_module,
        "create_scheduled_reminder",
        fake_create_scheduled_reminder,
    )

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
            "Idempotency-Key": "request-12345678",
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 425
    assert response.json() == {"detail": "Создание ещё выполняется."}


def test_create_tma_reminder_validates_idempotency_key_format(
    authenticated_client: TestClient,
) -> None:
    app.state.bot = object()
    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
            "Idempotency-Key": "short",
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 422


@pytest.mark.parametrize("schedule_type", ["once", "every_days"])
@pytest.mark.parametrize(
    ("now_text", "start_text", "expected_next", "expected_notice"),
    [
        (
            "2026-03-28T12:00:00+00:00",
            "2026-03-29T02:30:00",
            "2026-03-29T03:00:00+02:00",
            "Из-за перевода часов 29.03.2026 время 02:30 пропускается. "
            "Напоминание запланировано на 03:00 (Europe/Berlin).",
        ),
        (
            "2026-10-24T12:00:00+00:00",
            "2026-10-25T02:30:00",
            "2026-10-25T02:30:00+02:00",
            None,
        ),
    ],
)
def test_preview_resolves_clock_changes_without_losing_selected_time(
    authenticated_client,
    monkeypatch,
    schedule_type,
    now_text,
    start_text,
    expected_next,
    expected_notice,
) -> None:
    now = datetime.fromisoformat(now_text)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(reminder_service_module, "datetime", Clock)
    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    payload = {
        "reminder_text": "Сохранить выбранное время",
        "schedule_type": schedule_type,
        "start_at": start_text,
        "timezone_name": "Europe/Berlin",
    }
    if schedule_type == "every_days":
        payload["interval_days"] = 1
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)},
        json=payload,
    )

    assert response.status_code == 200
    assert response.json()["start_at"][:19] == start_text
    assert response.json()["next_run_at"] == expected_next
    assert response.json().get("next_run_notice") == expected_notice


def test_hourly_preview_reports_gap_for_the_next_slot(
    authenticated_client,
    monkeypatch,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2099-03-29T01:45:00+01:00").astimezone(tz)

    monkeypatch.setattr(reminder_service_module, "datetime", Clock)
    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)},
        json={
            "reminder_text": "Перерыв",
            "schedule_type": "every_hours",
            "interval_hours": 1,
            "window_end": "10:00",
            "start_at": "2099-03-29T01:30:00",
            "timezone_name": "Europe/Berlin",
        },
    )
    assert response.status_code == 200
    assert response.json()["next_run_at"] == "2099-03-29T03:00:00+02:00"
    assert "время 02:30" in response.json()["next_run_notice"]


def test_edit_preview_preserves_calendar_phase_when_anchor_date_was_skipped(
    authenticated_client,
) -> None:
    database_module.init_db()
    reminder_id = database_module.create_reminder_in_db(
        chat_id=100,
        reminder_text="Исходное расписание",
        schedule_type="every_days",
        interval_days=2,
        start_at=datetime.fromisoformat("2011-12-30T23:30:00-10:00"),
        timezone="Pacific/Apia",
    )
    before = dict(database_module.get_active_reminder_from_db(reminder_id))
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)},
        json={
            "reminder_id": reminder_id,
            "expected_revision": 1,
            "reminder_text": "Изменён только текст",
            "schedule_type": "every_days",
            "interval_days": 2,
            "start_at": "2011-12-30T23:30:00",
            "timezone_name": "Pacific/Apia",
        },
    )

    assert response.status_code == 200
    assert response.json()["start_at"] == "2011-12-30T23:30:00-10:00"
    assert dict(database_module.get_active_reminder_from_db(reminder_id)) == before


def test_preview_rejects_first_fold_occurrence_when_it_has_already_passed(
    authenticated_client,
    monkeypatch,
) -> None:
    now = datetime.fromisoformat("2026-10-25T01:15:00+00:00")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(reminder_service_module, "datetime", Clock)
    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100)},
        json={
            "reminder_text": "Первое 02:30 уже прошло",
            "schedule_type": "once",
            "start_at": "2026-10-25T02:30:00",
            "timezone_name": "Europe/Berlin",
        },
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "start_at must be in the future."}


def test_update_tma_reminder_endpoint_preserves_auto_delete_setting(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = object()
    app.state.bot = bot
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Старый текст",
        reminder_kind=REMINDER_KIND_TEXT,
        delete_after_two_days=False,
        schedule_type="every_days",
        start_at=datetime(2099, 6, 10, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
    )
    captured_data = []

    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: current_reminder,
    )

    def fake_update_active_reminder_for_chat(
        *,
        bot,
        reminder_id,
        chat_id,
        data,
        expected_revision,
    ):
        assert expected_revision == 1
        captured_data.append(data)
        return ReminderReadData(
            id=reminder_id,
            chat_id=chat_id,
            reminder_text=data.reminder_text,
            reminder_kind=data.reminder_kind,
            delete_after_two_days=data.delete_after_two_days,
            schedule_type=data.schedule_type,
            start_at=data.start_at,
            timezone_name=data.timezone_name,
            delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
            interval_days=data.interval_days,
        )

    monkeypatch.setattr(
        api_module,
        "update_active_reminder_for_chat",
        fake_update_active_reminder_for_chat,
    )

    response = authenticated_client.put(
        "/api/tma/reminders/42",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(
            delete_after_two_days=True,
            expected_revision=1,
        ),
    )

    assert response.status_code == 200
    assert len(captured_data) == 1
    assert captured_data[0].delete_after_two_days is True
    assert response.json()["delete_after_two_days"] is True


def test_update_tma_reminder_reports_rescheduling_failure(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Старый текст",
        schedule_type="every_days",
        start_at=datetime(2099, 6, 10, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
    )
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: current_reminder,
    )

    def fail_update(**kwargs):
        raise ReminderSchedulingError(
            "Reminder was updated in the database, but rescheduling failed."
        )

    monkeypatch.setattr(
        api_module,
        "update_active_reminder_for_chat",
        fail_update,
    )

    response = authenticated_client.put(
        "/api/tma/reminders/42",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(expected_revision=1),
    )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Reminder was updated, but rescheduling failed.",
    }


def test_update_tma_reminder_rejects_stale_revision(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()
    update_calls: list[object] = []
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Уже изменено",
        schedule_type="every_days",
        start_at=datetime(2099, 6, 10, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
        revision=2,
    )
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: current_reminder,
    )
    monkeypatch.setattr(
        api_module,
        "update_active_reminder_for_chat",
        lambda *args, **kwargs: update_calls.append((args, kwargs)),
    )

    response = authenticated_client.put(
        "/api/tma/reminders/42",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(expected_revision=1),
    )

    assert update_calls == []
    assert response.status_code == 409
    assert "changed" in response.json()["detail"]


def test_update_tma_reminder_rejects_unknown_reminder(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()
    update_calls: list[object] = []
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        api_module,
        "update_active_reminder_for_chat",
        lambda *args, **kwargs: update_calls.append((args, kwargs)),
    )

    response = authenticated_client.put(
        "/api/tma/reminders/42",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(expected_revision=1),
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Reminder not found."}
    assert update_calls == []


def test_preview_tma_reminder_rejects_stale_revision(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_reminder = ReminderReadData(
        id=42,
        chat_id=100,
        reminder_text="Уже изменено",
        schedule_type="every_days",
        start_at=datetime(2099, 6, 10, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
        revision=2,
    )
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda **kwargs: current_reminder,
    )

    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json={
            **build_create_reminder_request(expected_revision=1),
            "reminder_id": 42,
        },
    )

    assert response.status_code == 409
    assert "changed" in response.json()["detail"]


def test_preview_tma_reminder_rejects_oversized_id_before_lookup(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup_calls: list[object] = []
    monkeypatch.setattr(
        api_module,
        "get_active_reminder_for_chat",
        lambda *args, **kwargs: lookup_calls.append((args, kwargs)),
    )

    response = authenticated_client.post(
        "/api/tma/reminder-preview",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json={
            **build_create_reminder_request(expected_revision=1),
            "reminder_id": api_module.SQLITE_INT64_MAX + 1,
        },
    )

    assert response.status_code == 422
    assert lookup_calls == []


def test_update_tma_timezone_endpoint_accepts_valid_tma_init_data(
    authenticated_client: TestClient,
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

    response = authenticated_client.put(
        "/api/tma/timezone",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json={"timezone_name": "Europe/Moscow"},
    )

    assert response.status_code == 200
    assert captured_calls == [
        {
            "chat_id": 100,
            "timezone_name": "Europe/Moscow",
        }
    ]
    assert response.json() == {
        "chat_id": 100,
        "timezone_name": "Europe/Moscow",
    }


@pytest.mark.parametrize(
    ("timezone_name", "expected_status"),
    [("Europe/Moscow", 200), ("Invalid/Timezone", 400)],
)
def test_update_tma_timezone_preserves_reminders_through_real_database(
    authenticated_client: TestClient,
    timezone_name: str,
    expected_status: int,
) -> None:
    database_module.init_db()
    database_module.set_chat_timezone(100, "Asia/Yekaterinburg")
    database_module.set_chat_timezone(200, "UTC")
    for chat_id in (100, 200):
        database_module.create_reminder_in_db(
            chat_id=chat_id,
            reminder_text=f"Сохранить расписание чата {chat_id}",
            schedule_type="every_days",
            interval_days=3,
            start_at=datetime.fromisoformat("2099-06-08T12:12:00+05:00"),
            timezone="Asia/Yekaterinburg",
        )
    with database_module.get_connection() as connection:
        reminders_before = [
            dict(row)
            for row in connection.execute("SELECT * FROM reminders ORDER BY id")
        ]
        settings_before = {
            row["chat_id"]: dict(row)
            for row in connection.execute("SELECT * FROM chat_settings")
        }

    response = authenticated_client.put(
        "/api/tma/timezone",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json={"timezone_name": timezone_name},
    )

    assert response.status_code == expected_status
    with database_module.get_connection() as connection:
        reminders_after = [
            dict(row)
            for row in connection.execute("SELECT * FROM reminders ORDER BY id")
        ]
        settings_after = {
            row["chat_id"]: dict(row)
            for row in connection.execute("SELECT * FROM chat_settings")
        }
    assert reminders_after == reminders_before
    assert settings_after[200] == settings_before[200]
    if expected_status == 200:
        assert response.json() == {
            "chat_id": 100,
            "timezone_name": "Europe/Moscow",
        }
        assert settings_after[100]["timezone"] == "Europe/Moscow"
    else:
        assert response.json() == {"detail": "Invalid timezone name."}
        assert settings_after == settings_before


def test_delete_tma_reminder_endpoint_accepts_valid_tma_init_data(
    authenticated_client: TestClient,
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

    response = authenticated_client.delete(
        "/api/tma/reminders/42?expected_revision=1",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
    )

    assert response.status_code == 200
    assert captured_calls == [
        {
            "reminder_id": 42,
            "chat_id": 100,
            "expected_revision": 1,
        }
    ]
    assert response.json() == {
        "id": 42,
        "chat_id": 100,
        "deleted": True,
    }


def test_delete_tma_reminder_rejects_stale_revision(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_delete(**kwargs) -> bool:
        raise ReminderRevisionConflictError("stale revision")

    monkeypatch.setattr(
        api_module,
        "delete_active_reminder_for_chat",
        fail_delete,
    )

    response = authenticated_client.delete(
        "/api/tma/reminders/42?expected_revision=1",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
    )

    assert response.status_code == 409
    assert "changed" in response.json()["detail"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/tma/reminders/0?expected_revision=1",
        (f"/api/tma/reminders/{api_module.SQLITE_INT64_MAX + 1}?expected_revision=1"),
        "/api/tma/reminders/42?expected_revision=0",
        (f"/api/tma/reminders/42?expected_revision={api_module.SQLITE_INT64_MAX + 1}"),
    ],
)
def test_delete_tma_reminder_rejects_values_outside_sqlite_int64_range(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    service_calls: list[object] = []
    monkeypatch.setattr(
        api_module,
        "delete_active_reminder_for_chat",
        lambda *args, **kwargs: service_calls.append((args, kwargs)),
    )

    response = authenticated_client.delete(
        path,
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
    )

    assert response.status_code == 422
    assert service_calls == []


def test_create_tma_reminder_endpoint_requires_configured_bot(
    authenticated_client: TestClient,
) -> None:
    app.state.bot = None

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Bot is not configured for API."}


def test_create_tma_reminder_endpoint_rejects_invalid_timezone(
    authenticated_client: TestClient,
) -> None:
    app.state.bot = object()

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(
            timezone_name="Wrong/Timezone",
        ),
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid timezone name."}


def test_create_tma_reminder_endpoint_rejects_start_at_in_past(
    authenticated_client: TestClient,
) -> None:
    app.state.bot = object()

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(
            start_at="2000-01-01T00:00:00",
            timezone_name="UTC",
        ),
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "start_at must be in the future."}


def test_create_tma_reminder_endpoint_returns_service_validation_error(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.state.bot = object()

    def fake_create_scheduled_reminder(
        *,
        bot,
        chat_id: int,
        data,
    ) -> int:
        raise ValueError("reminder_text is required.")

    monkeypatch.setattr(
        api_module,
        "create_scheduled_reminder",
        fake_create_scheduled_reminder,
    )

    response = authenticated_client.post(
        "/api/tma/reminders",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json=build_create_reminder_request(),
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "reminder_text is required."}


def test_update_tma_timezone_endpoint_rejects_invalid_timezone(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_set_chat_timezone_for_chat(
        *,
        chat_id: int,
        timezone_name: str,
    ) -> bool:
        assert chat_id == 100
        assert timezone_name == "Wrong/Timezone"
        return False

    monkeypatch.setattr(
        api_module,
        "set_chat_timezone_for_chat",
        fake_set_chat_timezone_for_chat,
    )

    response = authenticated_client.put(
        "/api/tma/timezone",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
        json={"timezone_name": "Wrong/Timezone"},
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid timezone name."}


def test_delete_tma_reminder_endpoint_rejects_unknown_reminder(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_delete_active_reminder_for_chat(
        *,
        reminder_id: int,
        chat_id: int,
        expected_revision: int,
    ) -> bool:
        assert reminder_id == 42
        assert chat_id == 100
        assert expected_revision == 1
        return False

    monkeypatch.setattr(
        api_module,
        "delete_active_reminder_for_chat",
        fake_delete_active_reminder_for_chat,
    )

    response = authenticated_client.delete(
        "/api/tma/reminders/42?expected_revision=1",
        headers={
            TMA_INIT_DATA_HEADER: build_signed_init_data_for_chat(chat_id=100),
        },
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Reminder not found."}


def test_tma_static_files_disable_cache() -> None:
    response = TestClient(app).get("/tma/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["expires"] == "0"


def test_non_tma_response_keeps_default_cache_headers() -> None:
    response = TestClient(app).get("/not-tma")

    assert response.status_code == 404
    assert "cache-control" not in response.headers
    assert "pragma" not in response.headers
    assert "expires" not in response.headers


def test_api_not_found_response_disables_private_cache() -> None:
    response = TestClient(app).get("/api/does-not-exist")

    assert response.status_code == 404
    assert response.headers["cache-control"] == "private, no-store"
    assert TMA_INIT_DATA_HEADER.casefold() in {
        value.strip().casefold() for value in response.headers["vary"].split(",")
    }


def test_api_rejects_oversized_request_body_before_authentication() -> None:
    response = TestClient(app).post(
        "/api/tma/reminders",
        content=b"x" * (api_module.MAX_API_REQUEST_BODY_BYTES + 1),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json() == {"detail": "Request body is too large."}
    assert response.headers["cache-control"] == "private, no-store"


def test_api_body_limit_stops_reading_chunked_request_after_limit() -> None:
    read_count = 0
    downstream_called = False
    sent_messages: list[dict[str, object]] = []

    async def downstream(scope, receive, send) -> None:
        nonlocal downstream_called
        downstream_called = True

    async def receive() -> dict[str, object]:
        nonlocal read_count
        read_count += 1
        return {
            "type": "http.request",
            "body": b"x" * 8192,
            "more_body": True,
        }

    async def send(message: dict[str, object]) -> None:
        sent_messages.append(message)

    middleware = api_module.ApiRequestBodyLimitMiddleware(
        downstream,
        max_body_bytes=api_module.MAX_API_REQUEST_BODY_BYTES,
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/api/tma/reminders",
        "raw_path": b"/api/tma/reminders",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 443),
    }

    asyncio.run(middleware(scope, receive, send))

    assert downstream_called is False
    assert read_count == 3
    assert sent_messages[0]["status"] == 413


def test_api_body_limit_delegates_receive_after_replaying_buffer() -> None:
    source_messages = [
        {
            "type": "http.request",
            "body": b"small body",
            "more_body": False,
        },
        {"type": "http.disconnect"},
    ]
    original_reads = 0
    downstream_messages: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        nonlocal original_reads
        message = source_messages[original_reads]
        original_reads += 1
        return message

    async def downstream(scope, replay_receive, send) -> None:
        downstream_messages.append(await replay_receive())
        downstream_messages.append(await replay_receive())

    async def send(message: dict[str, object]) -> None:
        raise AssertionError("Downstream does not send a response in this unit test.")

    middleware = api_module.ApiRequestBodyLimitMiddleware(
        downstream,
        max_body_bytes=api_module.MAX_API_REQUEST_BODY_BYTES,
    )
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/test",
        "headers": [],
    }

    asyncio.run(middleware(scope, receive, send))

    assert original_reads == 2
    assert downstream_messages == source_messages


def test_unhandled_api_error_has_private_cache_and_allowed_cors_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_path = "/api/test-unhandled-error"

    if not any(getattr(route, "path", None) == test_path for route in app.routes):

        @app.get(test_path)
        def raise_unhandled_error() -> None:
            raise RuntimeError("sensitive internal detail")

    monkeypatch.setattr(
        api_module,
        "API_ALLOWED_ORIGINS",
        ["https://allowed.example"],
    )
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get(
        test_path,
        headers={"Origin": "https://allowed.example"},
    )

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error."}
    assert "sensitive internal detail" not in response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["access-control-allow-origin"] == (
        "https://allowed.example"
    )
    assert response.headers["access-control-allow-credentials"] == "true"
    vary_values = {
        value.strip().casefold() for value in response.headers["vary"].split(",")
    }
    assert {TMA_INIT_DATA_HEADER.casefold(), "origin"} <= vary_values
