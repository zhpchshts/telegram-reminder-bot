import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app import database
from app.reminder_mapping import build_reminder_read_data
from app.scheduler import get_latest_unhandled_run_at


def use_test_db(monkeypatch, tmp_path):
    test_db_path = tmp_path / "test_reminders.db"
    monkeypatch.setattr(database, "DB_PATH", test_db_path)
    database.init_db()

    return test_db_path


def test_get_connection_commits_transaction_and_closes_connection(
    monkeypatch,
    tmp_path,
) -> None:
    test_db_path = tmp_path / "connection-commit.db"
    monkeypatch.setattr(database, "DB_PATH", test_db_path)

    with database.get_connection() as connection:
        managed_connection = connection
        connection.execute("CREATE TABLE sample (value INTEGER NOT NULL)")
        connection.execute("INSERT INTO sample (value) VALUES (1)")

    with pytest.raises(sqlite3.ProgrammingError):
        managed_connection.execute("SELECT 1")

    verification_connection = sqlite3.connect(test_db_path)
    try:
        stored_value = verification_connection.execute(
            "SELECT value FROM sample"
        ).fetchone()[0]
    finally:
        verification_connection.close()

    assert stored_value == 1


def test_get_connection_rolls_back_transaction_and_closes_connection(
    monkeypatch,
    tmp_path,
) -> None:
    test_db_path = tmp_path / "connection-rollback.db"
    monkeypatch.setattr(database, "DB_PATH", test_db_path)
    with database.get_connection() as connection:
        connection.execute("CREATE TABLE sample (value INTEGER NOT NULL)")

    with pytest.raises(RuntimeError, match="rollback"):
        with database.get_connection() as connection:
            failed_connection = connection
            connection.execute("INSERT INTO sample (value) VALUES (1)")
            raise RuntimeError("rollback")

    with pytest.raises(sqlite3.ProgrammingError):
        failed_connection.execute("SELECT 1")

    verification_connection = sqlite3.connect(test_db_path)
    try:
        stored_count = verification_connection.execute(
            "SELECT COUNT(*) FROM sample"
        ).fetchone()[0]
    finally:
        verification_connection.close()

    assert stored_count == 0


def test_init_db_owns_connection_and_passes_explicit_migration_timestamp(
    monkeypatch,
) -> None:
    fixed_now = datetime(2026, 9, 2, 8, 30, 45, tzinfo=timezone.utc)
    fake_connection = object()
    events = []
    schema_call = {}

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    class FakeConnectionContext:
        def __enter__(self):
            events.append("enter")
            return fake_connection

        def __exit__(self, exc_type, exc_value, traceback) -> bool:
            events.append("exit")
            return False

    def fake_initialize_database_schema(
        connection,
        *,
        migration_now_utc: str,
    ) -> None:
        schema_call["connection"] = connection
        schema_call["migration_now_utc"] = migration_now_utc

    monkeypatch.setattr(database, "datetime", FrozenDateTime)
    monkeypatch.setattr(database, "get_connection", FakeConnectionContext)
    monkeypatch.setattr(
        database,
        "initialize_database_schema",
        fake_initialize_database_schema,
    )

    database.init_db()

    assert events == ["enter", "exit"]
    assert schema_call == {
        "connection": fake_connection,
        "migration_now_utc": "2026-09-02T08:30:45+00:00",
    }


@pytest.mark.parametrize(
    "missing_table",
    (
        "reminders",
        "chat_settings",
        "chat_delivery_membership",
        "reminder_completion_occurrences",
        "reminder_delivery_occurrences",
    ),
)
def test_required_database_schema_rejects_missing_core_table(
    monkeypatch,
    tmp_path,
    missing_table: str,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    with database.get_connection() as connection:
        connection.execute(f"DROP TABLE {missing_table}")

    with pytest.raises(
        sqlite3.OperationalError, match=f"no such table: {missing_table}"
    ):
        database.check_required_database_schema()


def test_required_database_schema_does_not_require_derived_cache_tables(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    with database.get_connection() as connection:
        connection.execute("DROP TABLE weather_location_cache")
        connection.execute("DROP TABLE weather_report_cache")

    database.check_required_database_schema()


def test_init_db_creates_database_file(monkeypatch, tmp_path) -> None:
    test_db_path = use_test_db(monkeypatch, tmp_path)

    assert test_db_path.exists()

    with database.get_connection() as connection:
        reminder_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(reminders)").fetchall()
        }
        completion_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(reminder_completion_occurrences)"
            ).fetchall()
        }
        completion_indexes = {
            row["name"]
            for row in connection.execute(
                "PRAGMA index_list(reminder_completion_occurrences)"
            ).fetchall()
        }
        delivery_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(reminder_delivery_occurrences)"
            ).fetchall()
        }
        delivery_indexes = {
            row["name"]
            for row in connection.execute(
                "PRAGMA index_list(reminder_delivery_occurrences)"
            ).fetchall()
        }
        reminder_indexes = {
            row["name"]
            for row in connection.execute("PRAGMA index_list(reminders)").fetchall()
        }

    assert "delivery_tracking_started_at_utc" in reminder_columns
    assert "last_handled_scheduled_for_utc" in reminder_columns
    assert {"interval_hours", "window_start", "window_end"} <= reminder_columns
    assert "requires_completion" in reminder_columns
    assert "repeat_interval_minutes" in reminder_columns
    assert "revision" in reminder_columns
    assert "client_request_id" in reminder_columns
    assert "client_request_hash" in reminder_columns
    assert "client_request_status" in reminder_columns
    assert "idx_reminders_client_request" in reminder_indexes
    assert "idx_reminders_chat_status" in reminder_indexes
    assert "idx_reminders_active_weather" in reminder_indexes
    assert {
        "delivery_claim_token",
        "delivery_claimed_at_utc",
        "reminder_revision",
        "completion_claim_token",
        "completion_next_attempt_at_utc",
        "completion_message_id",
        "completion_delivery_status",
    } <= completion_columns
    assert "idx_reminder_completion_occurrences_one_active" in completion_indexes
    assert "idx_reminder_completion_occurrences_due" in completion_indexes
    assert "idx_reminder_completion_occurrences_completion_due" in completion_indexes
    assert {
        "reminder_revision",
        "scheduled_for_utc",
        "delivery_attempts",
        "claim_token",
        "next_attempt_at_utc",
    } <= delivery_columns
    assert "idx_reminder_delivery_occurrences_due" in delivery_indexes
    assert "idx_reminder_delivery_occurrences_retention" in delivery_indexes


def test_create_reminder_is_idempotent_per_chat_and_payload(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    create_kwargs = {
        "chat_id": 100,
        "reminder_text": "Не создать дважды",
        "schedule_type": "once",
        "start_at": datetime(2099, 6, 8, 12, 12),
        "client_request_id": "request-12345678",
        "client_request_hash": "same-hash",
    }

    first_id, first_created, first_status = database.create_reminder_idempotently_in_db(
        **create_kwargs
    )
    second_id, second_created, second_status = (
        database.create_reminder_idempotently_in_db(**create_kwargs)
    )

    assert (first_id, first_created, first_status) == (1, True, "pending")
    assert (second_id, second_created, second_status) == (1, False, "pending")
    other_id, other_created, other_status = database.create_reminder_idempotently_in_db(
        **{**create_kwargs, "chat_id": 200}
    )
    assert (other_id, other_created, other_status) == (2, True, "pending")
    assert database.create_reminder_idempotently_in_db(
        **{**create_kwargs, "chat_id": 200}
    ) == (other_id, False, "pending")
    with database.get_connection() as connection:
        rows = connection.execute(
            "SELECT id, chat_id, text, revision FROM reminders ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        (first_id, 100, "Не создать дважды", 1),
        (other_id, 200, "Не создать дважды", 1),
    ]


def test_idempotency_key_rejects_different_payload_in_same_chat(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    common_kwargs = {
        "chat_id": 100,
        "reminder_text": "Первый запрос",
        "schedule_type": "once",
        "start_at": datetime(2099, 6, 8, 12, 12),
        "client_request_id": "request-12345678",
    }
    database.create_reminder_idempotently_in_db(
        **common_kwargs,
        client_request_hash="first-hash",
    )

    with pytest.raises(database.ReminderIdempotencyConflictError):
        database.create_reminder_idempotently_in_db(
            **common_kwargs,
            client_request_hash="different-hash",
        )


def test_active_reminder_limit_is_atomic_and_scoped_to_chat(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    monkeypatch.setattr(database, "MAX_ACTIVE_REMINDERS_PER_CHAT", 2)

    first_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Первое",
        schedule_type="once",
        start_at=datetime(2099, 6, 8, 12, 12),
    )
    database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Второе",
        schedule_type="once",
        start_at=datetime(2099, 6, 8, 12, 13),
    )

    with pytest.raises(database.ActiveReminderLimitError) as caught:
        database.create_reminder_in_db(
            chat_id=100,
            reminder_text="Лишнее",
            schedule_type="once",
            start_at=datetime(2099, 6, 8, 12, 14),
        )
    assert str(caught.value) == (
        "Достигнут лимит активных напоминаний в чате — 2. "
        "Чтобы создать ещё одно, удали ненужное."
    )

    other_chat_id = database.create_reminder_in_db(
        chat_id=200,
        reminder_text="Другой чат",
        schedule_type="once",
        start_at=datetime(2099, 6, 8, 12, 14),
    )
    assert other_chat_id == 3

    assert database.delete_active_reminder_for_chat_in_db(first_id, 100) is True
    replacement_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="После удаления",
        schedule_type="once",
        start_at=datetime(2099, 6, 8, 12, 15),
    )
    assert replacement_id == 4


@pytest.mark.parametrize("limit", [1, 100])
def test_delivery_occurrence_retention_deletes_only_old_terminal_rows(
    monkeypatch,
    tmp_path,
    limit,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Проверить retention",
        schedule_type="every_days",
        start_at=datetime(2099, 6, 8, 12, 12),
        interval_days=1,
    )
    now = datetime(2099, 7, 1, tzinfo=timezone.utc)
    old = (now - timedelta(days=8)).isoformat(timespec="seconds")
    fresh = (now - timedelta(days=1)).isoformat(timespec="seconds")
    rows = [
        ("2099-06-01T00:00:00+00:00", "sent", old),
        ("2099-06-02T00:00:00+00:00", "cancelled", old),
        ("2099-06-03T00:00:00+00:00", "failed", fresh),
        ("2099-06-04T00:00:00+00:00", "pending", old),
    ]
    with database.get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO reminder_delivery_occurrences (
                reminder_id, reminder_revision, chat_id, scheduled_for_utc,
                status, created_at_utc, updated_at_utc
            ) VALUES (?, 1, 100, ?, ?, ?, ?)
            """,
            [
                (reminder_id, scheduled_for, status, updated_at, updated_at)
                for scheduled_for, status, updated_at in rows
            ],
        )

    deleted_count = database.delete_terminal_reminder_delivery_occurrences(
        expired_before=now - timedelta(days=7),
        limit=limit,
    )

    assert deleted_count == min(limit, 2)
    with database.get_connection() as connection:
        remaining = connection.execute(
            """
            SELECT status, updated_at_utc
            FROM reminder_delivery_occurrences
            ORDER BY scheduled_for_utc
            """
        ).fetchall()
    expected = [
        ("failed", fresh),
        ("pending", old),
    ]
    if limit == 1:
        expected.insert(0, ("cancelled", old))
    assert [(row["status"], row["updated_at_utc"]) for row in remaining] == expected


def test_weather_location_cache_ttl_refreshes_and_cleans_derived_rows(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    with database.get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO weather_location_cache (
                location_key, name, latitude, longitude, updated_at
            ) VALUES (?, ?, 56.8, 60.6, ?)
            """,
            [
                ("old", "Старый", "2000-01-01T00:00:00+00:00"),
                ("fresh", "Свежий", "2099-01-01T00:00:00+00:00"),
            ],
        )

    assert database.get_cached_weather_location("old") is None
    assert database.get_cached_weather_location("fresh")["name"] == "Свежий"

    deleted_count = database.delete_expired_weather_location_cache(
        expired_before=datetime(2050, 1, 1, tzinfo=timezone.utc),
        limit=100,
    )

    assert deleted_count == 1
    with database.get_connection() as connection:
        remaining_keys = [
            row["location_key"]
            for row in connection.execute(
                "SELECT location_key FROM weather_location_cache"
            ).fetchall()
        ]
    assert remaining_keys == ["fresh"]


def test_init_db_invalidates_only_legacy_naive_weather_cache(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Сохранить пользовательские данные",
        schedule_type="once",
        start_at=datetime(2099, 6, 8, 12, 12),
    )
    database.set_chat_timezone(100, "Europe/Moscow")
    reminder_before = dict(database.get_active_reminder_from_db(reminder_id))
    with database.get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO weather_location_cache (
                location_key, name, latitude, longitude, updated_at
            ) VALUES (?, ?, 56.8, 60.6, ?)
            """,
            [
                ("legacy", "Старый кэш", "2026-08-26T12:00:00"),
                ("utc", "Актуальный кэш", "2026-08-26T12:00:00+00:00"),
            ],
        )

    database.init_db()
    database.init_db()

    assert dict(database.get_active_reminder_from_db(reminder_id)) == reminder_before
    assert database.get_chat_timezone(100) == "Europe/Moscow"
    with database.get_connection() as connection:
        cache_rows = connection.execute(
            "SELECT location_key, name, latitude, longitude, updated_at "
            "FROM weather_location_cache"
        ).fetchall()
    assert [tuple(row) for row in cache_rows] == [
        ("utc", "Актуальный кэш", 56.8, 60.6, "2026-08-26T12:00:00+00:00")
    ]


def test_init_db_preserves_existing_delivery_tracking_boundary(
    monkeypatch, tmp_path
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Не сбрасывать историю доставки",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 1, 10, 0),
        interval_days=1,
    )
    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE reminders
            SET delivery_tracking_started_at_utc = '2020-01-01T00:00:00+00:00',
                last_handled_scheduled_for_utc = '2026-07-02T05:00:00+00:00',
                last_sent_at_utc = '2026-07-02T05:04:00+00:00'
            WHERE id = ?
            """,
            (reminder_id,),
        )
    before = dict(database.get_active_reminder_from_db(reminder_id))

    database.init_db()
    database.init_db()

    assert dict(database.get_active_reminder_from_db(reminder_id)) == before


def test_membership_migration_preserves_reminders_settings_and_pause(
    monkeypatch, tmp_path
):
    use_test_db(monkeypatch, tmp_path)
    removal = datetime(2026, 8, 5, 12, tzinfo=timezone.utc)
    database.set_chat_timezone(-10, "Europe/Berlin")
    reminder_id = database.create_reminder_in_db(
        chat_id=-10,
        reminder_text="На завтра",
        schedule_type="once",
        start_at=removal + timedelta(days=1),
        timezone="UTC",
    )
    other = database.create_reminder_in_db(
        chat_id=-20,
        reminder_text="Другой чат",
        schedule_type="once",
        start_at=removal + timedelta(days=1),
        timezone="UTC",
    )
    with database.get_connection() as connection:
        connection.execute("DROP TABLE chat_delivery_membership")
    database.init_db()
    assert database.get_chat_delivery_membership(-10) is None
    before = dict(database.get_reminder_from_db(reminder_id))
    assert database.apply_chat_membership(
        -10, is_member=False, event_at=removal, update_id=20
    )
    database.init_db()
    assert dict(database.get_active_reminder_from_db(reminder_id)) == {
        **before,
        "delivery_paused": 1,
    }
    assert database.get_chat_timezone(-10) == "Europe/Berlin"
    assert [row["id"] for row in database.get_all_active_reminders()] == [other]

    returned = removal + timedelta(hours=1)
    processed = returned + timedelta(minutes=10)
    assert database.apply_chat_membership(
        -10, is_member=True, event_at=returned, update_id=21, resume_at=processed
    )
    for event_at, update_id in [(returned, 21), (returned, 20), (removal, 22)]:
        assert not database.apply_chat_membership(
            -10, is_member=False, event_at=event_at, update_id=update_id
        )
    assert dict(database.get_active_reminder_from_db(reminder_id)) == {
        **before,
        "delivery_resumed_at_utc": processed.isoformat(),
    }
    assert database.get_chat_timezone(-10) == "Europe/Berlin"


def test_startup_membership_reconciliation_requires_same_paused_group(
    monkeypatch, tmp_path
):
    use_test_db(monkeypatch, tmp_path)
    removed = datetime(2026, 5, 1, tzinfo=timezone.utc)
    returned = removed + timedelta(days=7)
    for chat_id in (-100, 100):
        database.create_reminder_in_db(
            chat_id=chat_id,
            reminder_text="В отсутствие бота",
            schedule_type="once",
            start_at=removed + timedelta(days=1),
            timezone="UTC",
        )
    for chat_id in (-100, -200, 100):
        database.apply_chat_membership(
            chat_id, is_member=False, event_at=removed, update_id=8
        )
    [snapshot] = database.list_paused_reminder_chats()
    assert snapshot["chat_id"] == -100

    database.apply_chat_membership(
        -100, is_member=False, event_at=returned, update_id=10
    )
    assert not database.resume_chat_if_still_paused(
        **dict(snapshot), resume_at=returned
    )
    assert database.get_chat_delivery_membership(-100)["is_member"] == 0
    [current] = database.list_paused_reminder_chats()
    assert database.resume_chat_if_still_paused(**dict(current), resume_at=returned)
    assert not database.resume_chat_if_still_paused(**dict(current), resume_at=returned)
    assert database.get_chat_delivery_membership(-100)["update_id"] == 10
    assert not database.get_active_reminders_for_chat(-100)
    assert database.get_active_reminders_for_chat(100)
    assert database.list_paused_reminder_chats() == []


def test_return_preserves_second_fold_once_that_is_still_in_the_future(
    monkeypatch, tmp_path
):
    use_test_db(monkeypatch, tmp_path)
    start = datetime.fromisoformat("2026-10-25T02:30:00+01:00")

    def make_once(tracking):
        reminder_id = database.create_reminder_in_db(
            chat_id=-10,
            reminder_text="В переход часов",
            schedule_type="once",
            start_at=start,
            timezone="Europe/Berlin",
        )
        with database.get_connection() as connection:
            connection.execute(
                "UPDATE reminders SET delivery_tracking_started_at_utc = ? WHERE id = ?",
                (tracking, reminder_id),
            )
        return reminder_id

    first_fold = make_once("2026-10-24T12:00:00+00:00")
    second_fold = make_once("2026-10-25T00:59:59+00:00")
    returned = datetime.fromisoformat("2026-10-25T01:00:00+00:00")
    assert database.apply_chat_membership(
        -10, is_member=True, event_at=returned, update_id=5
    )
    assert database.get_reminder_from_db(first_fold)["status"] == "missed"
    assert database.get_reminder_from_db(second_fold)["status"] == "active"


@pytest.mark.parametrize(
    ("column", "value", "error_type"),
    [
        ("start_at", "invalid-legacy-date", "ValueError"),
        ("timezone", "Invalid/Legacy-Zone", "ZoneInfoNotFoundError"),
    ],
)
def test_return_isolates_invalid_legacy_once(
    monkeypatch, tmp_path, caplog, column, value, error_type
):
    use_test_db(monkeypatch, tmp_path)
    returned = datetime(2026, 5, 1, tzinfo=timezone.utc)
    ids = [
        database.create_reminder_in_db(
            chat_id=-10,
            reminder_text="Напоминание",
            schedule_type="once",
            start_at=returned - timedelta(hours=1),
            timezone="UTC",
        )
        for _ in range(2)
    ]
    invalid, valid = ids
    with database.get_connection() as connection:
        connection.execute(
            f"UPDATE reminders SET {column} = ? WHERE id = ?", (value, invalid)
        )
    database.apply_chat_membership(-10, is_member=False, event_at=returned, update_id=5)
    assert database.apply_chat_membership(
        -10, is_member=True, event_at=returned, update_id=6
    )
    assert database.get_chat_delivery_membership(-10)["is_member"] == 1
    assert database.get_reminder_from_db(invalid)["status"] == "active"
    assert database.get_reminder_from_db(valid)["status"] == "missed"
    assert f"reminder_id={invalid} error_type={error_type}" in caplog.text
    assert value not in caplog.text


def test_init_db_adds_button_refreshes_to_existing_database(
    monkeypatch, tmp_path
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Существующее напоминание",
        schedule_type="once",
        start_at=datetime(2099, 6, 8, 12, 12),
    )
    database.set_chat_timezone(100, "Europe/Moscow")
    before = dict(database.get_active_reminder_from_db(reminder_id))
    with database.get_connection() as connection:
        connection.execute("DROP TABLE tma_button_refreshes")

    database.init_db()
    assert database.list_tma_button_refreshes() == []
    button = {
        "chat_id": 100,
        "message_id": 42,
        "chat_type": "private",
        "chat_title": None,
        "refresh_at": 1_800_000_000,
    }
    database.save_tma_button_refresh(**button)
    database.init_db()

    assert [dict(row) for row in database.list_tma_button_refreshes()] == [button]
    assert dict(database.get_active_reminder_from_db(reminder_id)) == before
    assert database.get_chat_timezone(100) == "Europe/Moscow"


def test_button_refreshes_are_scoped_to_chat_and_message(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)
    button = {
        "chat_id": -100,
        "message_id": 42,
        "chat_type": "supergroup",
        "chat_title": "Напоминания",
        "refresh_at": 1_800_000_000,
    }
    next_message = {**button, "message_id": 43}
    other_chat = {**button, "chat_id": -200}
    updated = {**button, "refresh_at": 1_802_505_600}
    for record in (button, next_message, other_chat, updated):
        database.save_tma_button_refresh(**record)

    records = [dict(row) for row in database.list_tma_button_refreshes()]
    assert len(records) == 3
    assert updated in records
    database.delete_tma_button_refresh(chat_id=-100, message_id=42)
    remaining = [dict(row) for row in database.list_tma_button_refreshes()]
    assert len(remaining) == 2
    assert next_message in remaining
    assert other_chat in remaining


def test_legacy_button_deadlines_move_to_six_days_after_issue_only_once(
    monkeypatch, tmp_path
) -> None:
    use_test_db(monkeypatch, tmp_path)
    now = 1_800_000_000
    day = 24 * 60 * 60
    button = {"chat_id": -100, "chat_type": "supergroup", "chat_title": "Группа"}
    deadlines = {
        1: now - 2 * day + 29 * day,  # Issued two days ago.
        2: now - 9 * day + 29 * day,  # The six-day deadline has passed.
        3: now - day,  # Already overdue under the old schedule.
        4: now + 30 * day,  # Too far ahead to be an ordinary renewal.
    }
    for message_id, refresh_at in deadlines.items():
        database.save_tma_button_refresh(
            **button, message_id=message_id, refresh_at=refresh_at
        )
    with database.get_connection() as connection:
        connection.execute("PRAGMA user_version = 0")

    def initialize_at(timestamp):
        with database.get_connection() as connection:
            database.initialize_database_schema(
                connection,
                migration_now_utc=datetime.fromtimestamp(
                    timestamp, timezone.utc
                ).isoformat(),
            )

    initialize_at(now)
    database.save_tma_button_refresh(**button, message_id=5, refresh_at=now + 6 * day)
    initialize_at(now + day)
    expected = {
        1: now + 4 * day,
        2: now,
        3: now - day,
        4: now + 30 * day,
        5: now + 6 * day,
    }
    assert sorted(
        (dict(row) for row in database.list_tma_button_refreshes()),
        key=lambda row: row["message_id"],
    ) == [
        {**button, "message_id": message_id, "refresh_at": refresh_at}
        for message_id, refresh_at in expected.items()
    ]


def test_init_db_adds_completion_publication_fields_without_losing_occurrence(
    monkeypatch, tmp_path
) -> None:
    test_db_path = tmp_path / "legacy-completion.db"
    with sqlite3.connect(test_db_path) as connection:
        connection.execute(
            """
            CREATE TABLE reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                schedule_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                start_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO reminders (
                id, chat_id, text, schedule_type, status, start_at, created_at
            ) VALUES (1, 100, 'Сохранить occurrence', 'once', 'active',
                      '2026-07-18T12:00:00', '2026-07-18T10:00:00')
            """
        )
        connection.execute(
            """
            CREATE TABLE reminder_completion_occurrences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reminder_id INTEGER NOT NULL,
                reminder_revision INTEGER NOT NULL DEFAULT 1,
                chat_id INTEGER NOT NULL,
                scheduled_for_utc TEXT NOT NULL,
                status TEXT NOT NULL,
                rendered_text TEXT NOT NULL,
                current_message_id INTEGER,
                current_message_sent_at_utc TEXT,
                next_repeat_at_utc TEXT,
                repeat_attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                delivery_claim_token TEXT,
                delivery_claimed_at_utc TEXT,
                completed_at_utc TEXT,
                completed_by_user_id INTEGER,
                completed_by_display_name TEXT,
                superseded_at_utc TEXT,
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL,
                UNIQUE(reminder_id, reminder_revision, scheduled_for_utc)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO reminder_completion_occurrences (
                reminder_id, reminder_revision, chat_id, scheduled_for_utc,
                status, rendered_text, created_at_utc, updated_at_utc
            ) VALUES (1, 1, 100, '2026-07-18T08:00:00+00:00',
                      'pending', 'Сохранить occurrence',
                      '2026-07-18T08:00:00+00:00',
                      '2026-07-18T08:00:00+00:00')
            """
        )

    monkeypatch.setattr(database, "DB_PATH", test_db_path)
    database.init_db()
    database.init_db()

    with database.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_completion_occurrences WHERE id = 1"
        ).fetchone()
    assert occurrence["rendered_text"] == "Сохранить occurrence"
    assert occurrence["status"] == "pending"
    assert occurrence["completion_attempts"] == 0
    assert occurrence["completion_message_id"] is None


def test_init_db_migrates_existing_reminders_without_losing_data(
    monkeypatch, tmp_path
) -> None:
    test_db_path = tmp_path / "legacy-reminders.db"
    with sqlite3.connect(test_db_path) as connection:
        connection.execute(
            """
            CREATE TABLE reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                schedule_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                start_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO reminders (
                chat_id, text, schedule_type, status, start_at, created_at
            ) VALUES (100, 'Сохранить меня', 'once', 'active',
                      '2026-07-18T12:00:00', '2026-07-18T10:00:00')
            """
        )

    monkeypatch.setattr(database, "DB_PATH", test_db_path)
    database.init_db()
    database.init_db()

    with database.get_connection() as connection:
        reminder = connection.execute(
            """
            SELECT text, reminder_kind, requires_completion,
                   repeat_interval_minutes, revision, last_sent_at_utc
            FROM reminders WHERE id = 1
            """
        ).fetchone()
        weather_index_sql = connection.execute(
            """
            SELECT sql
            FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_reminders_active_weather'
            """
        ).fetchone()["sql"]

    assert tuple(reminder) == ("Сохранить меня", "text", 0, None, 1, None)
    assert " ".join(weather_index_sql.split()).endswith(
        "WHERE status = 'active' AND reminder_kind = 'weather'"
    )


def test_create_reminder_in_db_returns_id(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Тестовое напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    assert reminder_id == 1

    reminder = database.get_active_reminder_from_db(reminder_id)
    assert reminder is not None
    tracking_started_at = datetime.fromisoformat(
        reminder["delivery_tracking_started_at_utc"]
    )
    assert tracking_started_at.tzinfo == timezone.utc
    assert reminder["last_handled_scheduled_for_utc"] is None
    assert reminder["revision"] == 1


def test_database_normalizes_disabled_completion_interval(
    monkeypatch, tmp_path
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Тестовое напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
        requires_completion=False,
        repeat_interval_minutes=60,
    )

    reminder = database.get_active_reminder_from_db(reminder_id)
    assert reminder["repeat_interval_minutes"] is None

    assert database.update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Обновлённое напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 9, 12, 12),
        requires_completion=False,
        repeat_interval_minutes=120,
    )
    reminder = database.get_active_reminder_from_db(reminder_id)
    assert reminder["repeat_interval_minutes"] is None


def test_update_reminder_resets_delivery_tracking_state(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="До изменения",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 1, 10, 0),
        interval_days=1,
    )

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE reminders
            SET
                delivery_tracking_started_at_utc = ?,
                last_handled_scheduled_for_utc = ?,
                last_sent_at_utc = ?
            WHERE id = ?
            """,
            (
                "2020-01-01T00:00:00+00:00",
                "2026-07-02T05:00:00+00:00",
                "2026-07-02T05:04:00+00:00",
                reminder_id,
            ),
        )

    assert database.update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="После изменения",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 3, 10, 0),
        interval_days=1,
    )

    reminder = database.get_active_reminder_from_db(reminder_id)
    assert reminder is not None
    assert datetime.fromisoformat(
        reminder["delivery_tracking_started_at_utc"]
    ) > datetime(2020, 1, 1, tzinfo=timezone.utc)
    assert reminder["last_handled_scheduled_for_utc"] is None
    assert reminder["last_sent_at_utc"] == "2026-07-02T05:04:00+00:00"
    assert reminder["revision"] == 2


@pytest.mark.parametrize(
    ("chat_id", "expected_revision"),
    [(200, 2), (100, 1)],
    ids=["foreign-chat", "stale-revision"],
)
def test_rejected_update_preserves_reminders_and_delivery_claims(
    monkeypatch, tmp_path, chat_id, expected_revision
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_ids = [
        database.create_reminder_in_db(
            chat_id=owner,
            reminder_text=f"Напоминание чата {owner}",
            schedule_type="every_days",
            start_at=datetime(2026, 7, 1, 10, 0),
            interval_days=1,
        )
        for owner in (100, 200)
    ]
    reminder_id = reminder_ids[0]
    assert database.update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Сохранить новую версию",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 2, 10, 0),
        interval_days=1,
        expected_revision=1,
    )
    now = datetime(2026, 7, 2, 10, 1, tzinfo=timezone.utc)
    claimed = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=2,
        scheduled_for_utc=now - timedelta(minutes=1),
        claim_token="current-owner",
        now=now,
        stale_before=now - timedelta(minutes=2),
        max_attempts=10,
    )
    assert claimed["outcome"] == "claimed"
    with database.get_connection() as connection:
        reminders_before = [
            dict(row)
            for row in connection.execute("SELECT * FROM reminders ORDER BY id")
        ]
        claim_before = dict(
            connection.execute("SELECT * FROM reminder_delivery_occurrences").fetchone()
        )

    assert (
        database.update_reminder_in_db(
            reminder_id=reminder_id,
            chat_id=chat_id,
            reminder_text="Недопустимая перезапись",
            schedule_type="once",
            start_at=datetime(2026, 7, 3, 12, 0),
            expected_revision=expected_revision,
        )
        is False
    )

    with database.get_connection() as connection:
        assert [
            dict(row)
            for row in connection.execute("SELECT * FROM reminders ORDER BY id")
        ] == reminders_before
        assert (
            dict(
                connection.execute(
                    "SELECT * FROM reminder_delivery_occurrences"
                ).fetchone()
            )
            == claim_before
        )


def test_mark_reminder_occurrence_handled_is_monotonic_and_atomic(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    repeating_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Регулярное",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 1, 10, 0),
        interval_days=1,
    )
    once_sent_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Одноразовое",
        schedule_type="once",
        start_at=datetime(2026, 7, 1, 11, 0),
    )
    once_missed_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Старая погода",
        schedule_type="once",
        start_at=datetime(2026, 7, 1, 12, 0),
    )
    newer = datetime(2026, 7, 3, 5, 0, tzinfo=timezone.utc)
    older = datetime(2026, 7, 2, 5, 0, tzinfo=timezone.utc)
    sent_at = newer + timedelta(minutes=5)

    assert database.mark_reminder_occurrence_handled(
        repeating_id, newer, sent_at=sent_at
    )
    assert not database.mark_reminder_occurrence_handled(
        repeating_id, older, sent_at=sent_at + timedelta(minutes=1)
    )
    assert database.mark_reminder_occurrence_handled(
        once_sent_id,
        newer,
        final_status="sent",
    )
    assert database.mark_reminder_occurrence_handled(
        once_missed_id,
        newer,
        final_status="missed",
    )

    with database.get_connection() as connection:
        rows = {
            row["id"]: row
            for row in connection.execute(
                "SELECT * FROM reminders ORDER BY id"
            ).fetchall()
        }

    assert rows[repeating_id]["last_handled_scheduled_for_utc"] == (
        "2026-07-03T05:00:00+00:00"
    )
    assert rows[repeating_id]["status"] == "active"
    assert rows[repeating_id]["last_sent_at_utc"] == sent_at.isoformat()
    assert rows[once_sent_id]["status"] == "sent"
    assert rows[once_sent_id]["last_handled_scheduled_for_utc"] == (
        "2026-07-03T05:00:00+00:00"
    )
    assert rows[once_missed_id]["status"] == "missed"
    assert rows[once_missed_id]["last_sent_at_utc"] is None

    assert (
        database.get_reminder_occurrence_handling_state(repeating_id, older)
        == "already_handled"
    )
    assert (
        database.get_reminder_occurrence_handling_state(
            repeating_id,
            newer + timedelta(days=1),
        )
        == "unhandled"
    )
    assert database.get_reminder_occurrence_handling_state(999_999, newer) == "missing"
    assert (
        database.get_reminder_occurrence_handling_state(
            once_sent_id,
            newer + timedelta(days=1),
        )
        == "inactive"
    )
    assert database.mark_reminder_occurrence_handled(
        repeating_id, newer + timedelta(days=1)
    )
    assert database.get_active_reminder_from_db(repeating_id)["last_sent_at_utc"] == (
        sent_at.isoformat()
    )


def test_occurrence_watermark_requires_expected_revision(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Новая ревизия",
        schedule_type="once",
        start_at=datetime(2026, 7, 1, 10, 0),
    )
    assert database.update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Изменённая ревизия",
        schedule_type="once",
        start_at=datetime(2026, 7, 2, 10, 0),
        expected_revision=1,
    )
    scheduled_for = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)

    assert not database.mark_reminder_occurrence_handled(
        reminder_id,
        scheduled_for,
        final_status="sent",
        expected_revision=1,
    )
    reminder = database.get_active_reminder_from_db(reminder_id)
    assert reminder is not None
    assert reminder["revision"] == 2
    assert reminder["status"] == "active"
    assert reminder["last_handled_scheduled_for_utc"] is None


def prepare_equivalent_delivery_claims(monkeypatch, tmp_path, requires_completion):
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Календарное срабатывание",
        schedule_type="every_days",
        start_at=datetime(2026, 3, 28, 9, 0),
        interval_days=1,
        timezone="Europe/Berlin",
        requires_completion=requires_completion,
        repeat_interval_minutes=60 if requires_completion else None,
    )
    table = (
        "reminder_completion_occurrences"
        if requires_completion
        else "reminder_delivery_occurrences"
    )

    def claim(scheduled_for, *, token, now, aliases=(), occurrence_id=None):
        kwargs = dict(
            reminder_id=reminder_id,
            expected_revision=1,
            scheduled_for_utc=scheduled_for,
            claim_token=token,
            now=now,
            stale_before=now - timedelta(minutes=2),
            equivalent_scheduled_for_utc=aliases,
            occurrence_id=occurrence_id,
        )
        if requires_completion:
            return database.claim_completion_occurrence_delivery(
                **kwargs, rendered_text="Календарное срабатывание"
            )
        return database.claim_reminder_delivery_occurrence(**kwargs, max_attempts=10)

    def rows():
        with database.get_connection() as connection:
            return [
                dict(row)
                for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")
            ]

    return reminder_id, table, claim, rows


@pytest.mark.parametrize("requires_completion", [False, True])
def test_chat_removal_retires_retries_and_return_accepts_only_future_claims(
    monkeypatch, tmp_path, requires_completion
):
    reminder_id, _, claim, rows = prepare_equivalent_delivery_claims(
        monkeypatch, tmp_path, requires_completion
    )
    due = datetime(2026, 3, 29, 7, tzinfo=timezone.utc)
    assert claim(due, token="in-progress", now=due)["outcome"] == "claimed"
    assert database.apply_chat_membership(
        100, is_member=False, event_at=due, update_id=5
    )
    future = due + timedelta(days=1)
    assert claim(future, token="absent", now=future)["outcome"] == "inactive"
    [cancelled] = rows()
    assert cancelled["status"] == "cancelled"

    returned = due + timedelta(hours=1)
    assert database.apply_chat_membership(
        100, is_member=True, event_at=returned, update_id=6
    )
    assert claim(due, token="stale", now=returned)["outcome"] == "inactive"
    assert claim(returned, token="at-boundary", now=returned)["outcome"] == "inactive"
    assert claim(future, token="future", now=future)["outcome"] == "claimed"
    assert database.get_reminder_from_db(reminder_id)["status"] == "active"


@pytest.mark.parametrize("with_checkpoint", [False, True])
def test_chat_removal_preserves_acknowledged_completion(
    monkeypatch, tmp_path, with_checkpoint
):
    use_test_db(monkeypatch, tmp_path)
    due = datetime(2026, 3, 29, 7, tzinfo=timezone.utc)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Подтвердить",
        schedule_type="once",
        start_at=due,
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=5,
        delete_after_two_days=True,
    )
    occurrence_id = database.claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=due,
        rendered_text="Подтвердить",
        claim_token="send",
        now=due,
        stale_before=due - timedelta(minutes=2),
    )["occurrence_id"]
    completed = database.complete_completion_occurrence(
        occurrence_id=occurrence_id,
        chat_id=100,
        callback_message_id=123,
        callback_message_sent_at=due,
        user_id=42,
        display_name="Пользователь",
        completed_at=due,
    )
    assert completed["outcome"] == "completing"
    claim_args = dict(
        occurrence_id=occurrence_id, now=due, stale_before=due - timedelta(minutes=2)
    )
    publication = database.claim_completion_publication(
        claim_token="first", **claim_args
    )
    assert publication["can_send"]
    if with_checkpoint:
        assert (
            database.checkpoint_completion_message(
                occurrence_id=occurrence_id,
                claim_token="first",
                message_id=456,
                sent_at=due,
            )
            == "checkpointed"
        )

    database.apply_chat_membership(100, is_member=False, event_at=due, update_id=5)
    database.apply_chat_membership(
        100, is_member=True, event_at=due + timedelta(hours=1), update_id=6
    )
    retry = database.claim_completion_publication(claim_token="second", **claim_args)
    if with_checkpoint:
        assert retry["outcome"] == "claimed"
        assert not retry["can_send"]
        assert database.finalize_completion_publication(
            occurrence_id=occurrence_id, claim_token="second", now=due
        )
    else:
        assert retry["outcome"] == "already_completed"
    assert database.get_reminder_from_db(reminder_id)["status"] == "sent"
    with database.get_connection() as connection:
        row = connection.execute(
            "SELECT status, completed_by_user_id FROM reminder_completion_occurrences WHERE id = ?",
            (occurrence_id,),
        ).fetchone()
    assert row["status"] == "completed"
    assert row["completed_by_user_id"] == 42


@pytest.mark.parametrize("requires_completion", [False, True])
@pytest.mark.parametrize("protection", ["retry", "claim"])
def test_equivalent_calendar_claim_preserves_durable_retry_and_claim(
    monkeypatch, tmp_path, requires_completion, protection
) -> None:
    reminder_id, table, claim, rows = prepare_equivalent_delivery_claims(
        monkeypatch, tmp_path, requires_completion
    )
    canonical = datetime.fromisoformat("2026-03-29T07:00:00+00:00")
    legacy = datetime.fromisoformat("2026-03-29T08:00:00+00:00")
    first = claim(
        legacy,
        token="old-process",
        now=datetime.fromisoformat("2026-03-29T08:01:00+00:00"),
    )
    occurrence_id = first["occurrence_id"]
    retry_column = (
        "next_repeat_at_utc" if requires_completion else "next_attempt_at_utc"
    )
    claim_column = "delivery_claim_token" if requires_completion else "claim_token"
    claimed_column = (
        "delivery_claimed_at_utc" if requires_completion else "claimed_at_utc"
    )
    if protection == "retry":
        with database.get_connection() as connection:
            connection.execute(
                f"UPDATE {table} SET {retry_column} = ?, {claim_column} = NULL, "
                f"{claimed_column} = NULL, last_error = ? WHERE id = ?",
                ("2026-03-29T08:05:00+00:00", "RetryAfter", occurrence_id),
            )
    database.init_db()
    before = rows()
    parent_before = dict(database.get_reminder_from_db(reminder_id))
    early = claim(
        canonical,
        aliases=(legacy,),
        token="new-process",
        now=datetime.fromisoformat("2026-03-29T08:02:00+00:00"),
    )
    assert early["outcome"] == (
        "retry_scheduled" if protection == "retry" else "delivery_in_progress"
    )
    assert rows() == before
    assert dict(database.get_reminder_from_db(reminder_id)) == parent_before

    due = claim(
        canonical,
        aliases=(legacy,),
        token="due-process",
        now=datetime.fromisoformat("2026-03-29T08:05:00+00:00"),
    )
    assert due["outcome"] == "claimed"
    assert due["occurrence_id"] == occurrence_id
    assert due["scheduled_for_utc"] == "2026-03-29T08:00:00+00:00"
    competing = claim(
        legacy,
        aliases=(canonical,),
        occurrence_id=occurrence_id,
        token="competing-worker",
        now=datetime.fromisoformat("2026-03-29T08:05:01+00:00"),
    )
    assert competing["outcome"] == "delivery_in_progress"
    assert len(rows()) == 1
    assert rows()[0][claim_column] == "due-process"


@pytest.mark.parametrize(
    ("requires_completion", "status", "outcome"),
    [
        (False, "sent", "already_handled"),
        (False, "failed", "attempts_exhausted"),
        (True, "active", "already_delivered"),
        (True, "completed", "already_completed"),
        (True, "failed", "inconsistent"),
    ],
)
def test_equivalent_terminal_occurrence_cancels_pending_sibling_without_resending(
    monkeypatch, tmp_path, requires_completion, status, outcome
) -> None:
    reminder_id, table, claim, rows = prepare_equivalent_delivery_claims(
        monkeypatch, tmp_path, requires_completion
    )
    canonical = datetime.fromisoformat("2026-10-25T00:30:00+00:00")
    legacy = datetime.fromisoformat("2026-10-25T01:30:00+00:00")
    now = datetime.fromisoformat("2026-10-25T01:31:00+00:00")
    completed = claim(canonical, token="first-fold", now=now)
    pending = claim(legacy, token="second-fold", now=now)
    with database.get_connection() as connection:
        connection.execute(
            f"UPDATE {table} SET status = ? WHERE id = ?",
            (status, completed["occurrence_id"]),
        )
    completed_before = rows()[0]
    result = claim(
        legacy,
        aliases=(canonical,),
        occurrence_id=pending["occurrence_id"],
        token="restarted-worker",
        now=now,
    )
    assert result["outcome"] == outcome
    assert rows()[0] == completed_before
    assert len(rows()) == 2
    assert rows()[1]["status"] == "cancelled"
    claim_column = "delivery_claim_token" if requires_completion else "claim_token"
    retry_column = (
        "next_repeat_at_utc" if requires_completion else "next_attempt_at_utc"
    )
    assert rows()[1][claim_column] is None
    assert rows()[1][retry_column] is None
    assert database.get_reminder_from_db(reminder_id)["revision"] == 1


@pytest.mark.parametrize("requires_completion", [False, True])
def test_equivalent_pending_sibling_waits_for_retry_then_leaves_due_queue(
    monkeypatch, tmp_path, requires_completion
) -> None:
    _, table, claim, rows = prepare_equivalent_delivery_claims(
        monkeypatch, tmp_path, requires_completion
    )
    canonical = datetime.fromisoformat("2026-03-29T07:00:00+00:00")
    legacy = datetime.fromisoformat("2026-03-29T08:00:00+00:00")
    now = datetime.fromisoformat("2026-03-29T08:02:00+00:00")
    retry_at = datetime.fromisoformat("2026-03-29T08:05:00+00:00")
    old = claim(legacy, token="old", now=now)
    sibling = claim(canonical, token="other-old-key", now=now)
    claim_column = "delivery_claim_token" if requires_completion else "claim_token"
    claimed_column = (
        "delivery_claimed_at_utc" if requires_completion else "claimed_at_utc"
    )
    retry_column = (
        "next_repeat_at_utc" if requires_completion else "next_attempt_at_utc"
    )
    with database.get_connection() as connection:
        connection.execute(
            f"UPDATE {table} SET {claim_column} = NULL, {claimed_column} = NULL, "
            f"{retry_column} = ?, last_error = ? WHERE id = ?",
            (retry_at.isoformat(), "RetryAfter", old["occurrence_id"]),
        )
        connection.execute(
            f"UPDATE {table} SET {claim_column} = NULL, {claimed_column} = NULL, "
            f"{retry_column} = ? WHERE id = ?",
            (now.isoformat(), sibling["occurrence_id"]),
        )
    before = rows()
    blocked = claim(canonical, aliases=(legacy,), token="early", now=now)
    assert blocked["outcome"] == "retry_scheduled"
    after = rows()
    assert after[0] == before[0]
    assert after[1][retry_column] == "2026-03-29T08:05:00+00:00"
    for key, value in before[1].items():
        if key not in {retry_column, "updated_at_utc"}:
            assert after[1][key] == value
    due_rows = (
        database.get_due_completion_occurrences
        if requires_completion
        else database.get_due_reminder_delivery_occurrences
    )
    assert due_rows(now=now, stale_before=now - timedelta(minutes=2), limit=100) == []
    due = claim(canonical, aliases=(legacy,), token="due", now=retry_at)
    assert due["outcome"] == "claimed"
    competing = claim(
        legacy,
        aliases=(canonical,),
        occurrence_id=old["occurrence_id"],
        token="competing",
        now=retry_at,
    )
    assert competing["outcome"] == "delivery_in_progress"
    if requires_completion:
        assert (
            database.activate_claimed_completion_occurrence(
                occurrence_id=due["occurrence_id"],
                claim_token="due",
                message_id=501,
                sent_at=retry_at,
            )["outcome"]
            == "activated"
        )
    else:
        assert database.finalize_reminder_delivery_occurrence(
            occurrence_id=due["occurrence_id"], claim_token="due", outcome="sent"
        )
    terminal = claim(
        legacy,
        aliases=(canonical,),
        occurrence_id=old["occurrence_id"],
        token="after-send",
        now=retry_at,
    )
    assert terminal["outcome"] == (
        "already_delivered" if requires_completion else "already_handled"
    )
    assert (
        due_rows(now=retry_at, stale_before=retry_at - timedelta(minutes=2), limit=100)
        == []
    )
    assert len(rows()) == 2


@pytest.mark.parametrize("parent_status", ["deleted", "missed"])
def test_completed_equivalent_cannot_reactivate_inactive_once_reminder(
    monkeypatch, tmp_path, parent_status
) -> None:
    reminder_id, table, claim, rows = prepare_equivalent_delivery_claims(
        monkeypatch, tmp_path, True
    )
    canonical = datetime.fromisoformat("2026-03-29T01:00:00+00:00")
    legacy = datetime.fromisoformat("2026-03-29T01:30:00+00:00")
    now = datetime.fromisoformat("2026-03-29T01:35:00+00:00")
    completed = claim(legacy, token="old-process", now=now)
    with database.get_connection() as connection:
        connection.execute(
            f"UPDATE {table} SET status = 'completed', completed_at_utc = ? WHERE id = ?",
            (now.isoformat(), completed["occurrence_id"]),
        )
        connection.execute(
            "UPDATE reminders SET schedule_type = 'once', status = ? WHERE id = ?",
            (parent_status, reminder_id),
        )
    parent_before = dict(database.get_reminder_from_db(reminder_id))
    occurrence_before = rows()
    result = claim(canonical, aliases=(legacy,), token="new-process", now=now)
    assert result["outcome"] == "inactive"
    assert dict(database.get_reminder_from_db(reminder_id)) == parent_before
    assert rows() == occurrence_before


@pytest.mark.parametrize("requires_completion", [False, True])
def test_equivalent_retry_keeps_other_fresh_claim_unchanged(
    monkeypatch, tmp_path, requires_completion
) -> None:
    _, table, claim, rows = prepare_equivalent_delivery_claims(
        monkeypatch, tmp_path, requires_completion
    )
    canonical = datetime.fromisoformat("2026-03-29T07:00:00+00:00")
    legacy = datetime.fromisoformat("2026-03-29T08:00:00+00:00")
    now = datetime.fromisoformat("2026-03-29T08:02:00+00:00")
    old = claim(legacy, token="old-retry", now=now)
    claim(canonical, token="fresh-owner", now=now)
    claim_column = "delivery_claim_token" if requires_completion else "claim_token"
    claimed_column = (
        "delivery_claimed_at_utc" if requires_completion else "claimed_at_utc"
    )
    retry_column = (
        "next_repeat_at_utc" if requires_completion else "next_attempt_at_utc"
    )
    with database.get_connection() as connection:
        connection.execute(
            f"UPDATE {table} SET {claim_column} = NULL, {claimed_column} = NULL, "
            f"{retry_column} = ? WHERE id = ?",
            ("2026-03-29T08:05:00+00:00", old["occurrence_id"]),
        )
    before = rows()
    result = claim(canonical, aliases=(legacy,), token="third-process", now=now)
    assert result["outcome"] == "retry_scheduled"
    assert rows() == before
    assert rows()[1][claim_column] == "fresh-owner"


@pytest.mark.parametrize("requires_completion", [False, True])
def test_equivalent_fold_watermark_blocks_retry_after_delivered_row_retention(
    monkeypatch, tmp_path, requires_completion
) -> None:
    reminder_id, _, claim, rows = prepare_equivalent_delivery_claims(
        monkeypatch, tmp_path, requires_completion
    )
    canonical = datetime.fromisoformat("2026-10-25T00:30:00+00:00")
    legacy = datetime.fromisoformat("2026-10-25T01:30:00+00:00")
    now = datetime.fromisoformat("2026-10-25T01:35:00+00:00")
    old = claim(legacy, token="old-fold", now=now)
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE reminders SET last_handled_scheduled_for_utc = ? WHERE id = ?",
            (canonical.isoformat(), reminder_id),
        )
    parent_before = dict(database.get_reminder_from_db(reminder_id))
    result = claim(
        legacy,
        aliases=(canonical,),
        occurrence_id=old["occurrence_id"],
        token="restored-worker",
        now=now,
    )
    assert result["outcome"] == (
        "obsolete" if requires_completion else "already_handled"
    )
    assert len(rows()) == 1
    assert rows()[0]["status"] == ("superseded" if requires_completion else "sent")
    assert dict(database.get_reminder_from_db(reminder_id)) == parent_before


def test_delivery_claim_serializes_processes_and_allows_stale_recovery(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Один occurrence",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 1, 10, 0),
        interval_days=1,
    )
    scheduled_for = datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 7, 2, 10, 1, tzinfo=timezone.utc)

    first = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="process-one",
        now=now,
        stale_before=now - timedelta(minutes=2),
        max_attempts=10,
    )
    second = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="process-two",
        now=now + timedelta(seconds=1),
        stale_before=now - timedelta(minutes=2),
        max_attempts=10,
    )

    assert first["outcome"] == "claimed"
    assert second["outcome"] == "delivery_in_progress"

    database.init_db()
    recovered = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="process-two",
        now=now + timedelta(minutes=3),
        stale_before=now + timedelta(minutes=1),
        max_attempts=10,
    )

    # If process one crashed after Telegram accepted the message, recovery may
    # send it again: the delivery contract is intentionally at-least-once.
    assert recovered["outcome"] == "claimed"
    assert recovered["delivery_attempts"] == 2
    assert recovered["is_recovery"] is True
    with database.get_connection() as connection:
        before = dict(
            connection.execute("SELECT * FROM reminder_delivery_occurrences").fetchone()
        )
    parent_before = dict(database.get_active_reminder_from_db(reminder_id))
    assert before["claim_token"] == "process-two"
    assert (
        database.refresh_reminder_delivery_claim(
            occurrence_id=first["occurrence_id"],
            claim_token="process-one",
            now=now + timedelta(minutes=4),
        )
        is False
    )
    assert (
        database.finalize_reminder_delivery_occurrence(
            occurrence_id=first["occurrence_id"],
            claim_token="process-one",
            outcome="sent",
        )
        is False
    )
    with database.get_connection() as connection:
        assert (
            dict(
                connection.execute(
                    "SELECT * FROM reminder_delivery_occurrences"
                ).fetchone()
            )
            == before
        )
    assert dict(database.get_active_reminder_from_db(reminder_id)) == parent_before


def test_delivery_claim_heartbeat_prevents_stale_recovery(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Продлить claim",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 1, 10, 0),
        interval_days=1,
    )
    scheduled_for = datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 7, 2, 10, 1, tzinfo=timezone.utc)
    claimed = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="process-one",
        now=now,
        stale_before=now - timedelta(minutes=2),
        max_attempts=10,
    )

    assert database.refresh_reminder_delivery_claim(
        occurrence_id=claimed["occurrence_id"],
        claim_token="process-one",
        now=now + timedelta(seconds=100),
    )
    second_now = now + timedelta(seconds=181)
    second = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="process-two",
        now=second_now,
        stale_before=second_now - timedelta(minutes=2),
        max_attempts=10,
    )

    assert second["outcome"] == "delivery_in_progress"


def test_delivery_retry_is_persistent_due_and_bounded(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Повторить доставку",
        schedule_type="once",
        start_at=datetime(2026, 7, 2, 10, 0),
    )
    scheduled_for = datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 7, 2, 10, 1, tzinfo=timezone.utc)
    first = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="attempt-one",
        now=now,
        stale_before=now - timedelta(minutes=2),
        max_attempts=2,
    )
    retry_at = now + timedelta(minutes=5)
    assert database.reschedule_reminder_delivery_occurrence(
        occurrence_id=first["occurrence_id"],
        claim_token="attempt-one",
        next_attempt_at=retry_at,
        last_error="TelegramNetworkError",
    )

    early = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="too-early",
        now=retry_at - timedelta(seconds=1),
        stale_before=now,
        max_attempts=2,
        occurrence_id=first["occurrence_id"],
    )
    due = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="attempt-two",
        now=retry_at,
        stale_before=now,
        max_attempts=2,
        occurrence_id=first["occurrence_id"],
    )
    assert early["outcome"] == "retry_scheduled"
    assert due["outcome"] == "claimed"
    assert due["delivery_attempts"] == 2
    concurrent_final_attempt = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="parallel-final-attempt",
        now=retry_at + timedelta(seconds=1),
        stale_before=retry_at - timedelta(minutes=1),
        max_attempts=2,
        occurrence_id=first["occurrence_id"],
    )
    assert concurrent_final_attempt["outcome"] == "delivery_in_progress"
    assert database.reschedule_reminder_delivery_occurrence(
        occurrence_id=first["occurrence_id"],
        claim_token="attempt-two",
        next_attempt_at=retry_at + timedelta(minutes=5),
        last_error="TelegramNetworkError",
    )

    exhausted = database.claim_reminder_delivery_occurrence(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=scheduled_for,
        claim_token="attempt-three",
        now=retry_at + timedelta(minutes=5),
        stale_before=retry_at,
        max_attempts=2,
        occurrence_id=first["occurrence_id"],
    )
    assert exhausted["outcome"] == "attempts_exhausted"
    with database.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT status FROM reminder_delivery_occurrences WHERE id = ?",
            (first["occurrence_id"],),
        ).fetchone()
        reminder = connection.execute(
            "SELECT status FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()
    assert occurrence["status"] == "failed"
    assert reminder["status"] == "missed"


def test_update_and_delete_cancel_pending_delivery_claims(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_ids = [
        database.create_reminder_in_db(
            chat_id=100,
            reminder_text=f"Напоминание {index}",
            schedule_type="every_days",
            start_at=datetime(2026, 7, 1, 10, 0),
            interval_days=1,
        )
        for index in (1, 2)
    ]
    now = datetime(2026, 7, 2, 10, 1, tzinfo=timezone.utc)
    for reminder_id in reminder_ids:
        database.claim_reminder_delivery_occurrence(
            reminder_id=reminder_id,
            expected_revision=1,
            scheduled_for_utc=datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc),
            claim_token=f"claim-{reminder_id}",
            now=now,
            stale_before=now - timedelta(minutes=2),
            max_attempts=10,
        )

    assert database.update_reminder_in_db(
        reminder_id=reminder_ids[0],
        chat_id=100,
        reminder_text="Обновлено",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 3, 10, 0),
        interval_days=1,
        expected_revision=1,
    )
    assert not database.delete_active_reminder_for_chat_in_db(
        reminder_ids[1],
        100,
        expected_revision=2,
    )
    with database.get_connection() as connection:
        still_pending = connection.execute(
            """
            SELECT status FROM reminder_delivery_occurrences
            WHERE reminder_id = ?
            """,
            (reminder_ids[1],),
        ).fetchone()
    assert still_pending["status"] == "pending"
    assert database.delete_active_reminder_for_chat_in_db(
        reminder_ids[1],
        100,
        expected_revision=1,
    )

    with database.get_connection() as connection:
        statuses = connection.execute(
            """
            SELECT reminder_id, status FROM reminder_delivery_occurrences
            ORDER BY reminder_id
            """
        ).fetchall()
    assert [(row["reminder_id"], row["status"]) for row in statuses] == [
        (reminder_ids[0], "cancelled"),
        (reminder_ids[1], "cancelled"),
    ]


def test_reminder_auto_delete_setting_is_stored_and_updated(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Тестовое напоминание",
        schedule_type="every_days",
        start_at=datetime(2026, 6, 8, 12, 12),
        interval_days=1,
        delete_after_two_days=True,
    )

    reminder = database.get_active_reminder_from_db(reminder_id)
    assert reminder is not None
    assert reminder["delete_after_two_days"] == 1

    assert database.update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Обновлённое напоминание",
        schedule_type="every_days",
        start_at=datetime(2026, 6, 9, 12, 12),
        interval_days=1,
        delete_after_two_days=False,
    )

    updated_reminder = database.get_active_reminder_from_db(reminder_id)
    assert updated_reminder is not None
    assert updated_reminder["delete_after_two_days"] == 0


def test_get_active_reminder_from_db(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Тестовое напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    reminder = database.get_active_reminder_from_db(reminder_id)

    assert reminder is not None
    assert reminder["id"] == reminder_id
    assert reminder["chat_id"] == 100
    assert reminder["text"] == "Тестовое напоминание"
    assert reminder["schedule_type"] == "once"
    assert reminder["status"] == "active"
    assert reminder["start_at"] == "2026-06-08T12:12:00"


def test_get_active_reminders_for_chat_returns_only_chat_reminders(
    monkeypatch, tmp_path
) -> None:
    use_test_db(monkeypatch, tmp_path)

    database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Напоминание первого чата",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )
    database.create_reminder_in_db(
        chat_id=200,
        reminder_text="Напоминание второго чата",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    reminders = database.get_active_reminders_for_chat(100)

    assert len(reminders) == 1
    assert reminders[0]["chat_id"] == 100
    assert reminders[0]["text"] == "Напоминание первого чата"


def test_get_all_active_reminders_returns_all_active(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Первое",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )
    database.create_reminder_in_db(
        chat_id=200,
        reminder_text="Второе",
        schedule_type="every_days",
        start_at=datetime(2026, 6, 8, 12, 12),
        interval_days=3,
    )

    reminders = database.get_all_active_reminders()

    assert len(reminders) == 2
    assert reminders[0]["text"] == "Первое"
    assert reminders[1]["text"] == "Второе"


def test_get_all_active_weather_reminders_filters_in_database(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Текстовое",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )
    active_weather_id = database.create_reminder_in_db(
        chat_id=200,
        reminder_text="Екатеринбург",
        reminder_kind="weather",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 13),
    )
    inactive_weather_id = database.create_reminder_in_db(
        chat_id=300,
        reminder_text="Москва",
        reminder_kind="weather",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 14),
    )
    database.set_reminder_status(inactive_weather_id, "sent")

    reminders = database.get_all_active_weather_reminders()

    assert [reminder["id"] for reminder in reminders] == [active_weather_id]
    assert reminders[0]["reminder_kind"] == "weather"


def test_count_active_chats_counts_unique_chats_with_active_reminders(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)

    database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Первое активное в первом чате",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )
    database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Второе активное в первом чате",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )
    database.create_reminder_in_db(
        chat_id=200,
        reminder_text="Активное во втором чате",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    deleted_reminder_id = database.create_reminder_in_db(
        chat_id=300,
        reminder_text="Удалённое напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )
    sent_reminder_id = database.create_reminder_in_db(
        chat_id=400,
        reminder_text="Отправленное напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    database.mark_reminder_as_deleted(deleted_reminder_id)
    database.set_reminder_status(sent_reminder_id, "sent")

    assert database.count_active_chats() == 2


def test_sent_status_hides_reminder_from_active(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Тестовое напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    database.set_reminder_status(reminder_id, "sent")

    assert database.get_active_reminder_from_db(reminder_id) is None
    assert database.get_all_active_reminders() == []


def test_mark_reminder_as_deleted_hides_it_from_active(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Тестовое напоминание",
        schedule_type="every_days",
        start_at=datetime(2026, 6, 8, 12, 12),
        interval_days=1,
    )

    database.mark_reminder_as_deleted(reminder_id)

    assert database.get_active_reminder_from_db(reminder_id) is None
    assert database.get_all_active_reminders() == []


def test_mark_reminder_as_missed_hides_it_from_active(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Тестовое напоминание",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    database.mark_reminder_as_missed(reminder_id)

    assert database.get_active_reminder_from_db(reminder_id) is None
    assert database.get_all_active_reminders() == []


@pytest.mark.parametrize("windowed", [False, True])
@pytest.mark.parametrize(
    ("operation", "microsecond", "due_now"),
    [
        ("create", 0, True),
        ("create", 1, False),
        ("change_time", 0, True),
        ("change_time", 750_000, False),
        ("edit_after_send", 0, False),
        ("edit_after_send", 750_000, False),
    ],
)
def test_hourly_tracking_starts_at_revision_time(
    monkeypatch, tmp_path, windowed, operation, microsecond, due_now
) -> None:
    use_test_db(monkeypatch, tmp_path)
    noon = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    saved_at = noon.replace(microsecond=microsecond)

    class Clock(datetime):
        current = saved_at if operation == "create" else noon - timedelta(hours=5)

        @classmethod
        def now(cls, tz=None):
            return (
                cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)
            )

    monkeypatch.setattr(database, "datetime", Clock)
    schedule = {
        "chat_id": 100,
        "schedule_type": "every_hours",
        "interval_hours": 4,
        "timezone": "UTC",
    }
    start_hour = 9 if operation == "change_time" else 8
    if windowed:
        schedule.update(window_start=f"{start_hour:02}:00", window_end="18:00")
    reminder_id = database.create_reminder_in_db(
        **schedule,
        start_at=noon.replace(hour=start_hour),
        reminder_text="Перерыв",
    )
    if operation == "edit_after_send":
        sent_at = noon.replace(microsecond=min(microsecond, 100_000))
        Clock.current = sent_at
        assert database.mark_reminder_occurrence_handled(
            reminder_id, noon, expected_revision=1, sent_at=sent_at
        )
        stored = database.get_active_reminder_from_db(reminder_id)
        assert stored["last_handled_scheduled_for_utc"] == noon.isoformat()
        assert stored["last_sent_at_utc"] == noon.isoformat()
    if operation != "create":
        Clock.current = saved_at
        if windowed:
            schedule["window_start"] = "08:00"
        for revision in (1, 2):
            assert database.update_reminder_in_db(
                **schedule,
                start_at=noon.replace(hour=8),
                reminder_id=reminder_id,
                reminder_text=f"Перерыв на чай {revision}",
                expected_revision=revision,
            )
    reminder = build_reminder_read_data(
        database.get_active_reminder_from_db(reminder_id)
    )
    assert reminder.last_handled_scheduled_for_utc is None
    assert reminder.delivery_tracking_started_at_utc == (
        saved_at + timedelta(microseconds=1)
        if operation == "edit_after_send" and microsecond == 0
        else saved_at
    )
    assert get_latest_unhandled_run_at(reminder, now=noon + timedelta(minutes=1)) == (
        noon if due_now else None
    )
    following = noon + timedelta(hours=4)
    assert get_latest_unhandled_run_at(reminder, now=following) == following


@pytest.mark.parametrize("idempotent", [False, True])
def test_hourly_schedule_is_stored_updated_and_cleared(
    monkeypatch, tmp_path, idempotent
) -> None:
    use_test_db(monkeypatch, tmp_path)
    common = {
        "chat_id": 100,
        "reminder_text": "Перерыв",
        "start_at": datetime(2099, 6, 8, 9, 15),
        "timezone": "Asia/Yekaterinburg",
    }
    hourly = {
        "schedule_type": "every_hours",
        "interval_hours": 3,
        "window_start": "09:15",
        "window_end": "18:45",
    }
    if idempotent:
        reminder_id, created, _status = database.create_reminder_idempotently_in_db(
            **common,
            **hourly,
            client_request_id="hourly-request",
            client_request_hash="hourly-hash",
        )
        assert created
    else:
        reminder_id = database.create_reminder_in_db(**common, **hourly)

    database.init_db()
    reminder = database.get_active_reminder_from_db(reminder_id)
    assert {key: reminder[key] for key in hourly} == hourly
    assert reminder["interval_days"] is None

    assert database.update_reminder_in_db(
        **common,
        reminder_id=reminder_id,
        expected_revision=1,
        schedule_type="every_hours",
        interval_hours=2,
        window_start="08:15",
        window_end="16:30",
    )
    reminder = database.get_reminder_from_db(reminder_id)
    assert reminder["interval_hours"] == 2
    assert reminder["window_start"] == "08:15"
    assert reminder["window_end"] == "16:30"

    assert database.update_reminder_in_db(
        **common,
        reminder_id=reminder_id,
        expected_revision=2,
        schedule_type="every_days",
        interval_days=1,
    )
    reminder = database.get_active_reminder_for_chat(reminder_id, 100)
    assert reminder["interval_hours"] is None
    assert reminder["window_start"] is None
    assert reminder["window_end"] is None
    assert reminder["interval_days"] == 1


def test_create_every_days_reminder_stores_interval_days(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Каждые три дня",
        schedule_type="every_days",
        start_at=datetime(2026, 6, 8, 12, 12),
        interval_days=3,
    )

    reminder = database.get_active_reminder_from_db(reminder_id)

    assert reminder is not None
    assert reminder["schedule_type"] == "every_days"
    assert reminder["interval_days"] == 3


def test_create_every_week_reminder_stores_interval_weeks_and_day(
    monkeypatch, tmp_path
) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Каждые две недели",
        schedule_type="every_week",
        start_at=datetime(2026, 6, 8, 12, 12),
        interval_weeks=2,
        day_of_week="MON",
    )

    reminder = database.get_active_reminder_from_db(reminder_id)

    assert reminder is not None
    assert reminder["schedule_type"] == "every_week"
    assert reminder["interval_weeks"] == 2
    assert reminder["day_of_week"] == "MON"


def test_create_monthly_weekday_reminder_stores_month_week_number_and_day(
    monkeypatch, tmp_path
) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Первый понедельник месяца",
        schedule_type="monthly_weekday",
        start_at=datetime(2026, 6, 8, 12, 12),
        month_week_number=1,
        day_of_week="MON",
    )

    reminder = database.get_active_reminder_from_db(reminder_id)

    assert reminder is not None
    assert reminder["schedule_type"] == "monthly_weekday"
    assert reminder["month_week_number"] == 1
    assert reminder["day_of_week"] == "MON"


def test_get_chat_timezone_returns_none_when_not_set(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    assert database.get_chat_timezone(100) is None


def test_set_chat_timezone_creates_setting(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    database.set_chat_timezone(100, "Asia/Yekaterinburg")

    assert database.get_chat_timezone(100) == "Asia/Yekaterinburg"


def test_set_chat_timezone_updates_existing_setting(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    database.set_chat_timezone(100, "Asia/Yekaterinburg")
    database.set_chat_timezone(100, "Europe/Moscow")

    assert database.get_chat_timezone(100) == "Europe/Moscow"


@pytest.mark.parametrize("previous_timezone", [None, "Asia/Yekaterinburg"])
def test_set_chat_timezone_preserves_existing_reminders(
    monkeypatch, tmp_path, previous_timezone
) -> None:
    use_test_db(monkeypatch, tmp_path)
    if previous_timezone is not None:
        database.set_chat_timezone(100, previous_timezone)
    database.set_chat_timezone(200, "UTC")

    for chat_id, reminder_timezone, status, start_at in [
        (100, "Asia/Yekaterinburg", "active", "2099-06-08T12:12:00+05:00"),
        (100, "UTC", "active", "2099-06-08T12:12:00+00:00"),
        (100, "Asia/Yekaterinburg", "sent", "2026-06-08T12:12:00+05:00"),
        (200, "Asia/Yekaterinburg", "active", "2099-06-08T12:12:00+05:00"),
    ]:
        reminder_id = database.create_reminder_in_db(
            chat_id=chat_id,
            reminder_text=f"Сохранить настройки: {chat_id}, {reminder_timezone}, {status}",
            schedule_type="once",
            start_at=datetime.fromisoformat(start_at),
            timezone=reminder_timezone,
        )
        if status != "active":
            database.set_reminder_status(reminder_id, status)

    with database.get_connection() as connection:
        reminders_before = [
            dict(row)
            for row in connection.execute("SELECT * FROM reminders ORDER BY id")
        ]
        other_chat_before = dict(
            connection.execute(
                "SELECT * FROM chat_settings WHERE chat_id = 200"
            ).fetchone()
        )

    database.set_chat_timezone(100, "Europe/Moscow")

    assert database.get_chat_timezone(100) == "Europe/Moscow"
    with database.get_connection() as connection:
        reminders_after = [
            dict(row)
            for row in connection.execute("SELECT * FROM reminders ORDER BY id")
        ]
        other_chat_after = dict(
            connection.execute(
                "SELECT * FROM chat_settings WHERE chat_id = 200"
            ).fetchone()
        )
    assert reminders_after == reminders_before
    assert other_chat_after == other_chat_before


def test_chat_timezones_are_isolated(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    database.set_chat_timezone(100, "Asia/Yekaterinburg")
    database.set_chat_timezone(200, "Europe/Moscow")

    assert database.get_chat_timezone(100) == "Asia/Yekaterinburg"
    assert database.get_chat_timezone(200) == "Europe/Moscow"


def test_get_active_reminder_for_chat_returns_only_matching_chat(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Напоминание первого чата",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
    )

    assert database.get_active_reminder_for_chat(reminder_id, 100) is not None
    assert database.get_active_reminder_for_chat(reminder_id, 200) is None


def test_create_monthly_day_reminder_stores_month_day(monkeypatch, tmp_path) -> None:
    use_test_db(monkeypatch, tmp_path)

    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Одиннадцатое число месяца",
        schedule_type="monthly_day",
        start_at=datetime(2026, 6, 11, 12, 12),
        month_day=11,
    )

    reminder = database.get_active_reminder_from_db(reminder_id)

    assert reminder is not None
    assert reminder["schedule_type"] == "monthly_day"
    assert reminder["month_day"] == 11


def test_prepared_weather_report_can_be_saved_read_and_deleted(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Екатеринбург; Хургада",
        reminder_kind="weather",
        schedule_type="once",
        start_at=datetime(2026, 7, 7, 9, 30),
    )

    scheduled_for = datetime(
        2026,
        7,
        7,
        4,
        30,
        tzinfo=timezone.utc,
    )

    assert database.save_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        scheduled_for=scheduled_for,
        reminder_text="Екатеринбург; Хургада",
        report_html="<b>Подготовленный прогноз</b>",
    )

    prepared_report = database.get_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        reminder_text="Екатеринбург; Хургада",
        earliest_scheduled_for=scheduled_for - timedelta(seconds=1),
        latest_scheduled_for=scheduled_for + timedelta(seconds=1),
    )

    assert prepared_report == {
        "scheduled_for_utc": "2026-07-07T04:30:00+00:00",
        "report_html": "<b>Подготовленный прогноз</b>",
    }

    database.delete_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        scheduled_for_utc="2026-07-07T04:30:00+00:00",
    )

    assert (
        database.get_prepared_weather_report(
            reminder_id=reminder_id,
            reminder_revision=1,
            reminder_text="Екатеринбург; Хургада",
            earliest_scheduled_for=scheduled_for - timedelta(seconds=1),
            latest_scheduled_for=scheduled_for + timedelta(seconds=1),
        )
        is None
    )


def test_prepared_weather_report_requires_matching_reminder_text(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Екатеринбург",
        reminder_kind="weather",
        schedule_type="once",
        start_at=datetime(2026, 7, 7, 9, 30),
    )

    scheduled_for = datetime(
        2026,
        7,
        7,
        4,
        30,
        tzinfo=timezone.utc,
    )

    assert database.save_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        scheduled_for=scheduled_for,
        reminder_text="Екатеринбург",
        report_html="<b>Старый прогноз</b>",
    )

    prepared_report = database.get_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        reminder_text="Екатеринбург; Хургада",
        earliest_scheduled_for=scheduled_for - timedelta(seconds=1),
        latest_scheduled_for=scheduled_for + timedelta(seconds=1),
    )

    assert prepared_report is None


def test_prepared_weather_report_rejects_stale_revision_and_is_invalidated(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Екатеринбург",
        reminder_kind="weather",
        schedule_type="once",
        start_at=datetime(2026, 7, 7, 20, 59),
    )
    scheduled_for = datetime(2026, 7, 7, 15, 59, tzinfo=timezone.utc)

    assert database.save_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        scheduled_for=scheduled_for,
        reminder_text="Екатеринбург",
        report_html="<b>Старая ревизия</b>",
    )
    assert database.update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Екатеринбург",
        reminder_kind="weather",
        schedule_type="once",
        start_at=datetime(2026, 7, 7, 21, 0),
        expected_revision=1,
    )

    # This models a revision-1 prefetch finishing after the update committed.
    assert not database.save_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        scheduled_for=scheduled_for,
        reminder_text="Екатеринбург",
        report_html="<b>Поздно завершившаяся старая ревизия</b>",
    )
    assert (
        database.get_prepared_weather_report(
            reminder_id=reminder_id,
            reminder_revision=2,
            reminder_text="Екатеринбург",
            earliest_scheduled_for=scheduled_for - timedelta(minutes=1),
            latest_scheduled_for=scheduled_for + timedelta(minutes=1),
        )
        is None
    )

    assert database.save_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=2,
        scheduled_for=scheduled_for,
        reminder_text="Екатеринбург",
        report_html="<b>Новая ревизия</b>",
    )
    database.delete_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=1,
        scheduled_for_utc="2026-07-07T15:59:00+00:00",
    )
    assert database.get_prepared_weather_report(
        reminder_id=reminder_id,
        reminder_revision=2,
        reminder_text="Екатеринбург",
        earliest_scheduled_for=scheduled_for - timedelta(seconds=1),
        latest_scheduled_for=scheduled_for + timedelta(seconds=1),
    ) == {
        "scheduled_for_utc": "2026-07-07T15:59:00+00:00",
        "report_html": "<b>Новая ревизия</b>",
    }
    assert database.delete_active_reminder_for_chat_in_db(
        reminder_id,
        100,
        expected_revision=2,
    )
    with database.get_connection() as connection:
        cache_count = connection.execute(
            "SELECT COUNT(*) FROM weather_report_cache WHERE reminder_id = ?",
            (reminder_id,),
        ).fetchone()[0]
    assert cache_count == 0


def test_delete_expired_prepared_weather_reports_removes_only_old_entries(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_ids = [
        database.create_reminder_in_db(
            chat_id=100 + index,
            reminder_text=reminder_text,
            reminder_kind="weather",
            schedule_type="once",
            start_at=datetime(2026, 7, 7, 9, 30),
        )
        for index, reminder_text in enumerate(("Екатеринбург", "Хургада"))
    ]

    expired_scheduled_for = datetime(
        2026,
        7,
        7,
        4,
        20,
        tzinfo=timezone.utc,
    )
    active_scheduled_for = datetime(
        2026,
        7,
        7,
        4,
        30,
        tzinfo=timezone.utc,
    )

    assert database.save_prepared_weather_report(
        reminder_id=reminder_ids[0],
        reminder_revision=1,
        scheduled_for=expired_scheduled_for,
        reminder_text="Екатеринбург",
        report_html="<b>Старый прогноз</b>",
    )
    assert database.save_prepared_weather_report(
        reminder_id=reminder_ids[1],
        reminder_revision=1,
        scheduled_for=active_scheduled_for,
        reminder_text="Хургада",
        report_html="<b>Актуальный прогноз</b>",
    )

    database.delete_expired_prepared_weather_reports(
        datetime(
            2026,
            7,
            7,
            4,
            25,
            tzinfo=timezone.utc,
        )
    )

    assert (
        database.get_prepared_weather_report(
            reminder_id=reminder_ids[0],
            reminder_revision=1,
            reminder_text="Екатеринбург",
            earliest_scheduled_for=expired_scheduled_for - timedelta(seconds=1),
            latest_scheduled_for=expired_scheduled_for + timedelta(seconds=1),
        )
        is None
    )
    assert database.get_prepared_weather_report(
        reminder_id=reminder_ids[1],
        reminder_revision=1,
        reminder_text="Хургада",
        earliest_scheduled_for=active_scheduled_for - timedelta(seconds=1),
        latest_scheduled_for=active_scheduled_for + timedelta(seconds=1),
    ) == {
        "scheduled_for_utc": "2026-07-07T04:30:00+00:00",
        "report_html": "<b>Актуальный прогноз</b>",
    }


def test_init_db_migrates_existing_weather_report_cache(
    monkeypatch,
    tmp_path,
) -> None:
    test_db_path = tmp_path / "test_reminders.db"
    monkeypatch.setattr(database, "DB_PATH", test_db_path)

    with sqlite3.connect(test_db_path) as connection:
        connection.execute(
            """
            CREATE TABLE weather_report_cache (
                reminder_id INTEGER NOT NULL,
                scheduled_for_utc TEXT NOT NULL,
                report_html TEXT NOT NULL,
                prepared_at_utc TEXT NOT NULL,
                PRIMARY KEY (reminder_id, scheduled_for_utc)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO weather_report_cache (
                reminder_id,
                scheduled_for_utc,
                report_html,
                prepared_at_utc
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                12,
                "2026-07-07T04:30:00+00:00",
                "<b>Старый прогноз</b>",
                "2026-07-07T04:25:00+00:00",
            ),
        )

    database.init_db()
    database.init_db()

    with database.get_connection() as connection:
        columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(weather_report_cache)"
            ).fetchall()
        }
        rows = connection.execute("SELECT * FROM weather_report_cache").fetchall()

    assert "reminder_text" in columns
    assert "reminder_revision" in columns
    assert rows == []


def test_reminder_message_deletion_queue_is_persistent_and_independent(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    reminder_id = database.create_reminder_in_db(
        chat_id=100,
        reminder_text="Ежедневное напоминание",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 7, 9, 0),
        interval_days=1,
        delete_after_two_days=True,
    )
    sent_at = datetime(2026, 7, 7, 4, 0, tzinfo=timezone.utc)
    delete_at = sent_at + timedelta(hours=47, minutes=45)

    assert database.enqueue_reminder_message_deletion(
        reminder_id=reminder_id,
        chat_id=100,
        message_id=501,
        sent_at=sent_at,
        delete_at=delete_at,
    )
    assert not database.enqueue_reminder_message_deletion(
        reminder_id=reminder_id,
        chat_id=100,
        message_id=501,
        sent_at=sent_at,
        delete_at=delete_at,
    )
    assert database.enqueue_reminder_message_deletion(
        reminder_id=None,
        chat_id=200,
        message_id=501,
        sent_at=sent_at,
        delete_at=delete_at,
    )

    assert database.update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Ежедневное напоминание",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 7, 9, 0),
        interval_days=1,
        delete_after_two_days=False,
    )

    database.mark_reminder_as_deleted(reminder_id)

    with database.get_connection() as connection:
        rows = connection.execute(
            "SELECT * FROM reminder_message_deletion_queue ORDER BY chat_id"
        ).fetchall()

    assert [(row["chat_id"], row["message_id"]) for row in rows] == [
        (100, 501),
        (200, 501),
    ]
    assert rows[0]["reminder_id"] == reminder_id
    assert rows[0]["message_id"] == 501
    assert rows[0]["delete_at_utc"] == "2026-07-09T03:45:00+00:00"
    assert rows[0]["next_attempt_at_utc"] == "2026-07-09T03:45:00+00:00"
    assert rows[1]["reminder_id"] is None
    assert rows[1]["delete_at_utc"] == "2026-07-09T03:45:00+00:00"
    assert rows[1]["next_attempt_at_utc"] == "2026-07-09T03:45:00+00:00"


def test_due_reminder_message_deletions_can_be_rescheduled_and_deleted(
    monkeypatch,
    tmp_path,
) -> None:
    use_test_db(monkeypatch, tmp_path)
    sent_at = datetime(2026, 7, 7, 4, 0, tzinfo=timezone.utc)
    delete_at = sent_at + timedelta(hours=47, minutes=45)
    database.enqueue_reminder_message_deletion(
        reminder_id=12,
        chat_id=100,
        message_id=501,
        sent_at=sent_at,
        delete_at=delete_at,
    )

    due_rows = database.get_due_reminder_message_deletions(
        delete_at,
        limit=10,
    )
    assert len(due_rows) == 1

    next_attempt_at = delete_at + timedelta(minutes=1)
    database.reschedule_reminder_message_deletion(
        queue_id=due_rows[0]["id"],
        delete_attempts=1,
        next_attempt_at=next_attempt_at,
        last_error="temporary error",
    )

    assert database.get_due_reminder_message_deletions(delete_at, limit=10) == []
    retried_rows = database.get_due_reminder_message_deletions(
        next_attempt_at,
        limit=10,
    )
    assert len(retried_rows) == 1
    assert retried_rows[0]["delete_attempts"] == 1
    assert retried_rows[0]["last_error"] == "temporary error"

    database.delete_reminder_message_deletion(retried_rows[0]["id"])
    assert (
        database.get_due_reminder_message_deletions(
            next_attempt_at,
            limit=10,
        )
        == []
    )


def test_init_db_migrates_existing_reminders_and_creates_deletion_queue(
    monkeypatch,
    tmp_path,
) -> None:
    test_db_path = tmp_path / "test_reminders.db"
    monkeypatch.setattr(database, "DB_PATH", test_db_path)

    with sqlite3.connect(test_db_path) as connection:
        connection.execute(
            """
            CREATE TABLE reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                schedule_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                start_at TEXT NOT NULL,
                interval_days INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO reminders (
                chat_id,
                text,
                schedule_type,
                status,
                start_at,
                interval_days,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                100,
                "Существующее напоминание",
                "every_days",
                "active",
                "2026-07-07T09:00:00",
                1,
                "2026-07-01T12:00:00",
            ),
        )

    database.init_db()
    database.init_db()

    with database.get_connection() as connection:
        reminder = connection.execute("SELECT * FROM reminders WHERE id = 1").fetchone()
        queue_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(reminder_message_deletion_queue)"
            ).fetchall()
        }
        queue_indexes = {
            row["name"]
            for row in connection.execute(
                "PRAGMA index_list(reminder_message_deletion_queue)"
            ).fetchall()
        }

    assert reminder is not None
    assert reminder["text"] == "Существующее напоминание"
    assert reminder["schedule_type"] == "every_days"
    assert reminder["interval_days"] == 1
    assert reminder["interval_hours"] is None
    assert reminder["window_start"] is None
    assert reminder["window_end"] is None
    assert reminder["delete_after_two_days"] == 0
    assert reminder["delivery_tracking_started_at_utc"] is not None
    assert (
        datetime.fromisoformat(reminder["delivery_tracking_started_at_utc"]).tzinfo
        == timezone.utc
    )
    assert reminder["last_handled_scheduled_for_utc"] is None
    assert {
        "id",
        "reminder_id",
        "chat_id",
        "message_id",
        "sent_at_utc",
        "delete_at_utc",
        "delete_attempts",
        "next_attempt_at_utc",
        "last_error",
    } <= queue_columns
    assert "idx_reminder_message_deletion_queue_next_attempt" in queue_indexes
    assert "idx_reminder_message_deletion_queue_delete_at" in queue_indexes
