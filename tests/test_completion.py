import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.methods import EditMessageText, SendMessage
import pytest

from app import completion_service as completion_service_module
from app import database as database_module
from app.completion_service import (
    claim_completion_callback,
    deliver_completion_occurrence,
    finish_completion_callback,
    publish_completion_occurrence,
    process_due_completion_occurrences,
    repeat_active_occurrence,
)
from app.database import (
    activate_claimed_completion_occurrence,
    checkpoint_completion_message,
    claim_completion_occurrence_delivery,
    claim_completion_publication,
    complete_completion_occurrence,
    create_reminder_in_db,
    delete_active_reminder_for_chat_in_db,
    get_active_reminder_from_db,
    get_due_completion_occurrences,
    finalize_completion_publication,
    reschedule_completion_occurrence_after_error,
    update_reminder_in_db,
)
from app.reminder_mapping import build_reminder_read_data


UTC = timezone.utc
ONCE_COMPLETION_EDIT = {
    "chat_id": 100,
    "message_id": 50,
    "text": "Закрыть задачу\n\n✅ Выполнено 18 июля в 14:01",
    "reply_markup": None,
}
ORIGINAL_DELETION = (50, "2026-07-18T09:00:00+00:00", "2026-07-20T08:45:00+00:00")


async def process_completion_callback(bot, **kwargs) -> str:
    result = await claim_completion_callback(**kwargs)
    await finish_completion_callback(bot, result)
    return str(result["response_text"])


class FakeBot:
    def __init__(self) -> None:
        self.sent = []
        self.deleted = []
        self.edited_text = []
        self.edited_markup = []
        self.next_message_id = 10
        self.sent_at = datetime(2026, 7, 18, 10, 0, tzinfo=UTC)

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        message = SimpleNamespace(
            message_id=self.next_message_id,
            date=self.sent_at,
        )
        self.next_message_id += 1
        return message

    async def delete_message(self, **kwargs):
        self.deleted.append(kwargs)
        return True

    async def edit_message_text(self, **kwargs):
        self.edited_text.append(kwargs)
        return True

    async def edit_message_reply_markup(self, **kwargs):
        self.edited_markup.append(kwargs)
        return True


def prepare_database(
    monkeypatch,
    tmp_path,
    *,
    delete_after_two_days=False,
    repeat_interval_minutes=60,
) -> int:
    monkeypatch.setattr(database_module, "DB_PATH", tmp_path / "completion.db")
    database_module.init_db()
    return create_reminder_in_db(
        chat_id=100,
        reminder_text="Проверить релиз",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 18, 12, 0),
        interval_days=1,
        timezone="UTC",
        delete_after_two_days=delete_after_two_days,
        requires_completion=True,
        repeat_interval_minutes=repeat_interval_minutes,
    )


def claim_occurrence(reminder_id: int, *, token: str = "claim-1"):
    now = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    return claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text="Проверить релиз",
        claim_token=token,
        now=now,
        stale_before=now - timedelta(minutes=2),
    )


@pytest.fixture
def publication_clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 7, 18, 9, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    monkeypatch.setattr(completion_service_module, "datetime", Clock)
    monkeypatch.setattr(database_module, "datetime", Clock)
    return Clock


def prepare_pending_publication(monkeypatch, tmp_path, *, clock):
    monkeypatch.setattr(database_module, "DB_PATH", tmp_path / "publication.db")
    completed_at = clock.current
    sent_at = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    clock.current = sent_at
    database_module.init_db()
    reminder_id = create_reminder_in_db(
        chat_id=100,
        reminder_text="Закрыть задачу",
        schedule_type="once",
        start_at=sent_at,
        timezone="UTC",
        delete_after_two_days=True,
        requires_completion=True,
        repeat_interval_minutes=60,
    )
    claim = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=sent_at,
        rendered_text="Закрыть задачу",
        claim_token="initial-send",
        now=sent_at,
        stale_before=sent_at - timedelta(minutes=2),
    )
    occurrence_id = claim["occurrence_id"]
    activate_claimed_completion_occurrence(
        occurrence_id=occurrence_id,
        claim_token="initial-send",
        message_id=50,
        sent_at=sent_at,
    )
    clock.current = completed_at
    result = complete_completion_occurrence(
        occurrence_id=occurrence_id,
        chat_id=100,
        callback_message_id=50,
        callback_message_sent_at=sent_at,
        user_id=200,
        display_name="Участник",
        completed_at=completed_at,
    )
    assert result["outcome"] == "completing"
    assert get_active_reminder_from_db(reminder_id) is None
    assert database_module.get_reminder_from_db(reminder_id)["status"] == "sent"
    return reminder_id, occurrence_id


def read_completion_occurrence(occurrence_id):
    with database_module.get_connection() as connection:
        return connection.execute(
            "SELECT * FROM reminder_completion_occurrences WHERE id = ?",
            (occurrence_id,),
        ).fetchone()


def queued_deletions():
    with database_module.get_connection() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT message_id, sent_at_utc, delete_at_utc "
                "FROM reminder_message_deletion_queue ORDER BY message_id"
            )
        ]


def simulate_legacy_publication(occurrence_id):
    # Older releases queued deletions only after sending a separate message.
    with database_module.get_connection() as connection:
        row = connection.execute(
            "UPDATE reminder_completion_occurrences SET completion_delivery_status = 'pending' "
            "WHERE id = ? AND status = 'completing' AND completion_message_id IS NULL "
            "RETURNING chat_id, current_message_id",
            (occurrence_id,),
        ).fetchone()
        connection.execute(
            "DELETE FROM reminder_message_deletion_queue WHERE chat_id = ? AND message_id = ?",
            tuple(row),
        )


def test_activation_and_watermark_are_committed_together(monkeypatch, tmp_path) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim = claim_occurrence(reminder_id)

    result = activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )

    assert result["outcome"] == "activated"
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
        reminder = connection.execute(
            "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()
    assert occurrence["status"] == "active"
    assert occurrence["reminder_revision"] == 1
    assert occurrence["current_message_id"] == 50
    assert occurrence["next_repeat_at_utc"] == "2026-07-18T10:01:00+00:00"
    assert occurrence["delivery_claim_token"] is None
    assert reminder["last_handled_scheduled_for_utc"] == "2026-07-18T08:00:00+00:00"
    assert reminder["last_sent_at_utc"] == "2026-07-18T09:01:00+00:00"
    assert (
        build_reminder_read_data(
            get_active_reminder_from_db(reminder_id)
        ).awaiting_completion
        is True
    )


def test_awaiting_completion_is_false_without_delivered_occurrence(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)

    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))

    assert reminder.awaiting_completion is False


def test_reentry_for_active_occurrence_only_repairs_watermark(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminders SET last_handled_scheduled_for_utc = NULL WHERE id = ?",
            (reminder_id,),
        )

    result = claim_occurrence(reminder_id, token="claim-2")

    assert result["outcome"] == "already_delivered"
    with database_module.get_connection() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM reminder_completion_occurrences"
        ).fetchone()[0]
        watermark = connection.execute(
            "SELECT last_handled_scheduled_for_utc FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()[0]
    assert count == 1
    assert watermark == "2026-07-18T08:00:00+00:00"


@pytest.mark.parametrize(
    ("window", "delay", "should_repeat"),
    [
        (("08:00", "10:00"), timedelta(minutes=30), True),
        (("08:00", "09:10"), timedelta(minutes=30), False),
        (("08:00", "10:00"), timedelta(hours=1), False),
        (("08:00", "10:00"), timedelta(days=1), False),
        ((None, None), timedelta(hours=1), False),
    ],
)
def test_hourly_completion_repeats_stop_outside_current_slot_and_keep_button(
    publication_clock, window, delay, should_repeat
):
    database_module.init_db()
    first = publication_clock.current.replace(minute=0)
    publication_clock.current = first
    reminder_id = create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        start_at=first,
        timezone="UTC",
        interval_hours=1,
        window_start=window[0],
        window_end=window[1],
        requires_completion=True,
        repeat_interval_minutes=30,
    )
    bot = FakeBot()
    bot.sent_at = first
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    assert (
        asyncio.run(deliver_completion_occurrence(bot, reminder, first, "Перерыв"))
        == "sent"
    )
    publication_clock.current = bot.sent_at = first + delay
    asyncio.run(process_due_completion_occurrences(bot))
    assert len(bot.sent) == (2 if should_repeat else 1)
    with database_module.get_connection() as connection:
        row = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
    assert row["status"] == "active"
    assert (row["next_repeat_at_utc"] is not None) == should_repeat
    result = complete_completion_occurrence(
        occurrence_id=row["id"],
        chat_id=100,
        callback_message_id=row["current_message_id"],
        callback_message_sent_at=datetime.fromisoformat(
            row["current_message_sent_at_utc"]
        ),
        user_id=200,
        display_name="Участник",
        completed_at=publication_clock.current,
    )
    assert result["outcome"] == "completed"


def test_overdue_pending_hourly_completion_is_not_sent_at_night(publication_clock):
    database_module.init_db()
    first = publication_clock.current.replace(minute=0)
    reminder_id = create_reminder_in_db(
        chat_id=100,
        reminder_text="Перерыв",
        schedule_type="every_hours",
        start_at=first,
        timezone="UTC",
        interval_hours=1,
        window_start="08:00",
        window_end="09:00",
        requires_completion=True,
        repeat_interval_minutes=30,
    )
    claim = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=first,
        rendered_text="Перерыв",
        claim_token="hourly",
        now=first,
        stale_before=first - timedelta(minutes=2),
    )
    assert claim["outcome"] == "claimed"
    publication_clock.current = first + timedelta(hours=3)
    bot = FakeBot()
    asyncio.run(process_due_completion_occurrences(bot))
    assert bot.sent == []
    with database_module.get_connection() as connection:
        row = connection.execute(
            "SELECT status FROM reminder_completion_occurrences"
        ).fetchone()
    assert row["status"] == "superseded"
    assert get_active_reminder_from_db(reminder_id) is not None


def test_reentry_for_completed_once_occurrence_repairs_parent_state(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(database_module, "DB_PATH", tmp_path / "completed-once.db")
    database_module.init_db()
    reminder_id = create_reminder_in_db(
        chat_id=100,
        reminder_text="Закрыть задачу",
        schedule_type="once",
        start_at=datetime(2026, 7, 18, 12, 0),
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=60,
    )
    claim = claim_occurrence(reminder_id)
    complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=100,
        callback_message_id=77,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )
    with database_module.get_connection() as connection:
        connection.execute(
            """
            UPDATE reminders
            SET status = 'active', last_handled_scheduled_for_utc = NULL
            WHERE id = ?
            """,
            (reminder_id,),
        )

    result = claim_occurrence(reminder_id, token="claim-2")

    assert result["outcome"] == "already_completed"
    with database_module.get_connection() as connection:
        reminder = connection.execute(
            "SELECT status, last_handled_scheduled_for_utc FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()
    assert reminder["status"] == "sent"
    assert reminder["last_handled_scheduled_for_utc"] == "2026-07-18T08:00:00+00:00"


def test_fast_callback_completes_pending_and_invalidates_claim(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim = claim_occurrence(reminder_id)

    completed = complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=100,
        callback_message_id=77,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )
    stale_activation = activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=77,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )

    assert completed["outcome"] == "completed"
    assert stale_activation["outcome"] == "completed_same"
    assert get_active_reminder_from_db(reminder_id)["last_sent_at_utc"] == (
        "2026-07-18T09:00:00+00:00"
    )
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
    assert occurrence["status"] == "completed"
    assert occurrence["delivery_claim_token"] is None
    assert occurrence["completed_by_user_id"] == 200


@pytest.mark.parametrize("activate_first", [False, True], ids=["pending", "active"])
def test_foreign_chat_cannot_complete_occurrence(
    monkeypatch, tmp_path, activate_first
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim = claim_occurrence(reminder_id)
    sent_at = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    if activate_first:
        assert (
            activate_claimed_completion_occurrence(
                occurrence_id=claim["occurrence_id"],
                claim_token="claim-1",
                message_id=50,
                sent_at=sent_at,
            )["outcome"]
            == "activated"
        )
    with database_module.get_connection() as connection:
        before = dict(
            connection.execute(
                "SELECT * FROM reminder_completion_occurrences"
            ).fetchone()
        )
    parent_before = dict(get_active_reminder_from_db(reminder_id))

    result = complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=200,
        callback_message_id=50,
        callback_message_sent_at=sent_at,
        user_id=200,
        display_name="Другой чат",
        completed_at=sent_at + timedelta(minutes=1),
    )

    assert result["outcome"] == "wrong_chat"
    with database_module.get_connection() as connection:
        assert (
            dict(
                connection.execute(
                    "SELECT * FROM reminder_completion_occurrences"
                ).fetchone()
            )
            == before
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM reminder_message_deletion_queue"
            ).fetchone()[0]
            == 0
        )
    assert dict(get_active_reminder_from_db(reminder_id)) == parent_before


def test_stale_pending_can_be_reclaimed_and_old_token_loses(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    first = claim_occurrence(reminder_id)

    now = datetime(2026, 7, 18, 9, 3, tzinfo=UTC)
    second = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text="Проверить релиз",
        claim_token="claim-2",
        now=now,
        stale_before=now - timedelta(minutes=2),
    )
    stale = activate_claimed_completion_occurrence(
        occurrence_id=first["occurrence_id"],
        claim_token="claim-1",
        message_id=70,
        sent_at=now,
    )

    assert second["outcome"] == "claimed"
    assert second["is_recovery"] is True
    assert stale["outcome"] == "stale"


def test_fresh_pending_claim_is_not_reclaimed(monkeypatch, tmp_path) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim_occurrence(reminder_id)
    now = datetime(2026, 7, 18, 9, 1, tzinfo=UTC)

    second = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text="Проверить релиз",
        claim_token="claim-2",
        now=now,
        stale_before=now - timedelta(minutes=2),
    )

    assert second["outcome"] == "delivery_in_progress"
    with database_module.get_connection() as connection:
        token = connection.execute(
            "SELECT delivery_claim_token FROM reminder_completion_occurrences"
        ).fetchone()[0]
    assert token == "claim-1"


def test_update_before_claim_prevents_stale_delivery(monkeypatch, tmp_path) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    stale_reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    assert stale_reminder.revision == 1
    assert update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Новый текст",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 19, 12, 0),
        interval_days=1,
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=30,
    )
    bot = FakeBot()

    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            stale_reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "stale_revision"
    assert bot.sent == []
    with database_module.get_connection() as connection:
        occurrence_count = connection.execute(
            "SELECT COUNT(*) FROM reminder_completion_occurrences"
        ).fetchone()[0]
        revision = connection.execute(
            "SELECT revision FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()[0]
    assert occurrence_count == 0
    assert revision == 2


def test_pending_worker_does_not_recreate_cancelled_old_revision_after_update(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim_occurrence(reminder_id)
    with database_module.get_connection() as connection:
        stale_due = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()

    assert update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Новый текст",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 19, 12, 0),
        interval_days=1,
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=30,
    )
    monkeypatch.setattr(
        completion_service_module,
        "get_due_completion_occurrences",
        lambda **kwargs: [stale_due],
    )
    bot = FakeBot()

    asyncio.run(process_due_completion_occurrences(bot))

    assert bot.sent == []
    with database_module.get_connection() as connection:
        occurrences = connection.execute(
            """
            SELECT reminder_revision, status, rendered_text, scheduled_for_utc
            FROM reminder_completion_occurrences
            """
        ).fetchall()
    assert [tuple(row) for row in occurrences] == [
        (1, "cancelled", "Проверить релиз", "2026-07-18T08:00:00+00:00")
    ]


def test_older_pending_retry_cannot_supersede_newer_active_occurrence(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    older = claim_occurrence(reminder_id, token="older-claim")
    assert reschedule_completion_occurrence_after_error(
        occurrence_id=older["occurrence_id"],
        expected_status="pending",
        expected_message_id=None,
        next_attempt_at=datetime(2026, 7, 18, 10, 0, tzinfo=UTC),
        attempts=1,
        last_error="retry later",
    )
    newer = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        rendered_text="Новое срабатывание",
        claim_token="newer-claim",
        now=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
        stale_before=datetime(2026, 7, 18, 8, 59, tzinfo=UTC),
    )
    assert (
        activate_claimed_completion_occurrence(
            occurrence_id=newer["occurrence_id"],
            claim_token="newer-claim",
            message_id=90,
            sent_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
        )["outcome"]
        == "activated"
    )

    obsolete = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        occurrence_id=older["occurrence_id"],
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text="Проверить релиз",
        claim_token="late-older-claim",
        now=datetime(2026, 7, 18, 10, 1, tzinfo=UTC),
        stale_before=datetime(2026, 7, 18, 9, 59, tzinfo=UTC),
    )

    assert obsolete["outcome"] == "obsolete"
    with database_module.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT scheduled_for_utc, status, next_repeat_at_utc,
                   delivery_claim_token
            FROM reminder_completion_occurrences
            ORDER BY scheduled_for_utc
            """
        ).fetchall()
    assert tuple(rows[0]) == (
        "2026-07-18T08:00:00+00:00",
        "superseded",
        None,
        None,
    )
    assert rows[1]["status"] == "active"


def test_old_pending_activation_loses_to_newer_occurrence(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    original_send = bot.send_message

    async def send_older_after_newer_wins(**kwargs):
        message = await original_send(**kwargs)
        newer = claim_completion_occurrence_delivery(
            reminder_id=reminder_id,
            expected_revision=1,
            scheduled_for_utc=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
            rendered_text="Новое срабатывание",
            claim_token="newer-claim",
            now=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
            stale_before=datetime(2026, 7, 18, 8, 59, tzinfo=UTC),
        )
        activation = activate_claimed_completion_occurrence(
            occurrence_id=newer["occurrence_id"],
            claim_token="newer-claim",
            message_id=90,
            sent_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
        )
        assert activation["outcome"] == "activated"
        return message

    bot.send_message = send_older_after_newer_wins

    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "sent_unrecorded"
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    with database_module.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT scheduled_for_utc, status, current_message_id
            FROM reminder_completion_occurrences
            ORDER BY scheduled_for_utc
            """
        ).fetchall()
    assert tuple(rows[0]) == ("2026-07-18T08:00:00+00:00", "superseded", None)
    assert tuple(rows[1]) == ("2026-07-18T09:00:00+00:00", "active", 90)


def test_old_pending_fast_callback_cannot_complete_over_newer_occurrence(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    older = claim_occurrence(reminder_id, token="older-claim")
    newer = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        rendered_text="Новое срабатывание",
        claim_token="newer-claim",
        now=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
        stale_before=datetime(2026, 7, 18, 8, 59, tzinfo=UTC),
    )
    activate_claimed_completion_occurrence(
        occurrence_id=newer["occurrence_id"],
        claim_token="newer-claim",
        message_id=90,
        sent_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )

    result = complete_completion_occurrence(
        occurrence_id=older["occurrence_id"],
        chat_id=100,
        callback_message_id=80,
        callback_message_sent_at=datetime(2026, 7, 18, 8, 1, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 2, tzinfo=UTC),
    )

    assert result["outcome"] == "inactive"
    with database_module.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT scheduled_for_utc, status, current_message_id
            FROM reminder_completion_occurrences
            ORDER BY scheduled_for_utc
            """
        ).fetchall()
    assert tuple(rows[0]) == ("2026-07-18T08:00:00+00:00", "superseded", None)
    assert tuple(rows[1]) == ("2026-07-18T09:00:00+00:00", "active", 90)


def test_pending_retry_after_longer_than_claim_timeout_is_not_reclaimed_early(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))

    class RetryAfterBot(FakeBot):
        async def send_message(self, **kwargs):
            raise TelegramRetryAfter(
                method=SendMessage(chat_id=100, text="Проверить релиз"),
                message="Too Many Requests",
                retry_after=600,
            )

    result = asyncio.run(
        deliver_completion_occurrence(
            RetryAfterBot(),
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )
    assert result == "delivery_failed"

    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
    retry_at = datetime.fromisoformat(occurrence["next_repeat_at_utc"])
    before_retry = retry_at - timedelta(minutes=5)
    assert occurrence["delivery_claim_token"] is None
    assert occurrence["delivery_claimed_at_utc"] is None
    assert (
        get_due_completion_occurrences(
            now=before_retry,
            stale_before=before_retry - timedelta(minutes=2),
            limit=100,
        )
        == []
    )

    claim = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text="Проверить релиз",
        claim_token="early-retry",
        now=before_retry,
        stale_before=before_retry - timedelta(minutes=2),
    )
    assert claim["outcome"] == "retry_scheduled"


def test_terminal_failure_finalizes_one_time_reminder_as_missed(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(database_module, "DB_PATH", tmp_path / "terminal-once.db")
    database_module.init_db()
    reminder_id = create_reminder_in_db(
        chat_id=100,
        reminder_text="Недоступная задача",
        schedule_type="once",
        start_at=datetime(2026, 7, 18, 12, 0),
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=60,
    )
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))

    class ForbiddenBot(FakeBot):
        async def send_message(self, **kwargs):
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=100, text="Недоступная задача"),
                message="Forbidden",
            )

    result = asyncio.run(
        deliver_completion_occurrence(
            ForbiddenBot(),
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Недоступная задача",
        )
    )

    assert result == "delivery_failed"
    with database_module.get_connection() as connection:
        occurrence_status = connection.execute(
            "SELECT status FROM reminder_completion_occurrences"
        ).fetchone()[0]
        parent = connection.execute(
            "SELECT status, last_handled_scheduled_for_utc FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()
    assert occurrence_status == "failed"
    assert tuple(parent) == ("missed", "2026-07-18T08:00:00+00:00")

    recovery = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text="Недоступная задача",
        claim_token="restart-claim",
        now=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        stale_before=datetime(2026, 7, 18, 8, 58, tzinfo=UTC),
    )
    assert recovery["outcome"] == "inactive"


@pytest.mark.parametrize("auto_delete", [False, True])
def test_recovered_first_delivery_keeps_delay_out_of_repeats_and_result(
    monkeypatch, tmp_path, publication_clock, auto_delete
) -> None:
    reminder_id = prepare_database(
        monkeypatch, tmp_path, delete_after_two_days=auto_delete
    )
    claim = claim_occurrence(reminder_id)
    bot = FakeBot()
    publication_clock.current += timedelta(minutes=3)
    bot.sent_at = publication_clock.current
    asyncio.run(process_due_completion_occurrences(bot))

    [first] = bot.sent
    notice = "⚠️ Доставлено с опозданием\nПо плану — 08:00 · 18 июля 2026"
    assert first["text"] == f"🔔 Проверить релиз\n\n{notice}"
    [entity] = first["entities"]
    assert entity.type == "italic"
    assert entity.extract_from(first["text"]) == notice

    publication_clock.current += timedelta(hours=1)
    bot.sent_at = publication_clock.current
    asyncio.run(process_due_completion_occurrences(bot))
    assert bot.sent[1] == {
        "chat_id": 100,
        "text": "🔁 Проверить релиз",
        "reply_markup": first["reply_markup"],
    }
    assert queued_deletions() == []
    publication_clock.current += timedelta(minutes=20)
    # The reminder was created in UTC. The chat is already on the next day.
    database_module.set_chat_timezone(100, "Pacific/Kiritimati")
    asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=claim["occurrence_id"],
            chat_id=100,
            callback_message_id=11,
            callback_message_sent_at=bot.sent_at,
            user_id=200,
            display_name="Участник",
        )
    )
    assert bot.edited_text == [
        {
            "chat_id": 100,
            "message_id": 11,
            "text": "Проверить релиз\n\n✅ Выполнено 19 июля в 00:24",
            "reply_markup": None,
        }
    ]
    assert len(bot.sent) == 2
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    due = bot.sent_at + timedelta(hours=47, minutes=45)
    assert queued_deletions() == (
        [(11, bot.sent_at.isoformat(), due.isoformat())] if auto_delete else []
    )


@pytest.mark.parametrize("sent_at", ["2026-07-18T09:00:00+00:00", None])
def test_pending_with_message_id_is_recovered_without_resending(
    monkeypatch, tmp_path, sent_at
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim = claim_occurrence(reminder_id)
    with database_module.get_connection() as connection:
        connection.execute(
            """
            UPDATE reminder_completion_occurrences
            SET current_message_id = 55, current_message_sent_at_utc = ?
            WHERE id = ?
            """,
            (sent_at, claim["occurrence_id"]),
        )
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()

    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "already_delivered"
    assert bot.sent == []
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT status, current_message_id FROM reminder_completion_occurrences"
        ).fetchone()
        watermark = connection.execute(
            "SELECT last_handled_scheduled_for_utc FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()[0]
    assert tuple(occurrence) == ("active", 55)
    assert watermark == "2026-07-18T08:00:00+00:00"
    assert get_active_reminder_from_db(reminder_id)["last_sent_at_utc"] == sent_at


def test_update_atomically_cancels_live_occurrence(monkeypatch, tmp_path) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim_occurrence(reminder_id)

    updated = update_reminder_in_db(
        reminder_id=reminder_id,
        chat_id=100,
        reminder_text="Новый текст",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 19, 12, 0),
        interval_days=1,
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=30,
    )

    assert updated is True
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
        reminder = connection.execute(
            "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()
    assert reminder["text"] == "Новый текст"
    assert occurrence["status"] == "cancelled"
    assert occurrence["delivery_claim_token"] is None


def test_delete_atomically_cancels_live_occurrence(monkeypatch, tmp_path) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim_occurrence(reminder_id)

    deleted = delete_active_reminder_for_chat_in_db(reminder_id, 100)

    assert deleted is True
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
        reminder = connection.execute(
            "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()
    assert reminder["status"] == "deleted"
    assert occurrence["status"] == "cancelled"
    assert occurrence["delivery_claim_token"] is None


def test_repeat_rechecks_parent_before_sending_stale_due_row(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    claim = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )
    with database_module.get_connection() as connection:
        stale_due_row = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
    assert delete_active_reminder_for_chat_in_db(reminder_id, 100) is True
    bot = FakeBot()

    asyncio.run(repeat_active_occurrence(bot, stale_due_row))

    assert bot.sent == []


def test_delivery_sends_button_and_does_not_duplicate_active(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    scheduled_for = datetime(2026, 7, 18, 8, 0, tzinfo=UTC)

    first = asyncio.run(
        deliver_completion_occurrence(bot, reminder, scheduled_for, "Проверить релиз")
    )
    second = asyncio.run(
        deliver_completion_occurrence(bot, reminder, scheduled_for, "Проверить релиз")
    )

    assert first == "sent"
    assert second == "already_delivered"
    assert len(bot.sent) == 1
    with database_module.get_connection() as connection:
        occurrence_id = connection.execute(
            "SELECT id FROM reminder_completion_occurrences"
        ).fetchone()[0]
    assert bot.sent[0]["chat_id"] == 100
    assert bot.sent[0]["text"] == "🔔 Проверить релиз"
    assert bot.sent[0]["reply_markup"].model_dump(exclude_none=True) == {
        "inline_keyboard": [
            [
                {
                    "text": "Отметить выполненным",
                    "callback_data": f"completion_done:{occurrence_id}",
                }
            ]
        ]
    }


def test_successful_send_with_failed_activation_is_deleted_and_not_watermarked(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()

    def fail_activation(**kwargs):
        raise database_module.sqlite3.OperationalError("simulated commit failure")

    monkeypatch.setattr(
        completion_service_module,
        "activate_claimed_completion_occurrence",
        fail_activation,
    )

    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "sent_unrecorded"
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT status, current_message_id FROM reminder_completion_occurrences"
        ).fetchone()
        watermark = connection.execute(
            "SELECT last_handled_scheduled_for_utc FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()[0]
    assert tuple(occurrence) == ("pending", None)
    assert watermark is None


def test_sender_keeps_message_completed_by_fast_callback(monkeypatch, tmp_path) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    original_activation = activate_claimed_completion_occurrence

    def complete_before_activation(**kwargs):
        complete_completion_occurrence(
            occurrence_id=kwargs["occurrence_id"],
            chat_id=100,
            callback_message_id=kwargs["message_id"],
            callback_message_sent_at=kwargs["sent_at"],
            user_id=200,
            display_name="Участник",
            completed_at=kwargs["sent_at"] + timedelta(seconds=1),
        )
        return original_activation(**kwargs)

    monkeypatch.setattr(
        completion_service_module,
        "activate_claimed_completion_occurrence",
        complete_before_activation,
    )

    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "sent"
    assert bot.deleted == []


def test_sender_keeps_fast_callback_source_when_edit_fails(
    monkeypatch, tmp_path, publication_clock
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path, delete_after_two_days=True)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))

    class FastCallbackBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            self.edited_text.append(kwargs)
            raise RuntimeError("temporary network failure")

        async def send_message(self, **kwargs):
            message = await super().send_message(**kwargs)
            callback_data = kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            self.occurrence_id = int(callback_data.split(":")[1])
            response = await process_completion_callback(
                self,
                occurrence_id=self.occurrence_id,
                chat_id=100,
                callback_message_id=message.message_id,
                callback_message_sent_at=message.date,
                user_id=200,
                display_name="Участник",
            )
            assert response == "Выполнено."
            return message

    bot = FastCallbackBot()
    bot.sent_at = publication_clock.current
    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "sent"
    assert len(bot.sent) == 1
    assert [edit["message_id"] for edit in bot.edited_text] == [10]
    assert bot.deleted == bot.edited_markup == []
    occurrence = read_completion_occurrence(bot.occurrence_id)
    assert occurrence["status"] == "completing"
    assert occurrence["current_message_id"] == 10
    assert occurrence["completed_by_user_id"] == 200
    assert occurrence["next_repeat_at_utc"] is None
    assert occurrence["completion_next_attempt_at_utc"] == "2026-07-18T09:02:00+00:00"
    assert queued_deletions() == [
        (10, "2026-07-18T09:01:00+00:00", "2026-07-20T08:46:00+00:00")
    ]


def test_update_during_send_prevents_activation_and_deletes_extra_message(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    original_send = bot.send_message

    async def send_then_update(**kwargs):
        message = await original_send(**kwargs)
        update_reminder_in_db(
            reminder_id=reminder_id,
            chat_id=100,
            reminder_text="Новый текст",
            schedule_type="every_days",
            start_at=datetime(2026, 7, 19, 12, 0),
            interval_days=1,
            timezone="UTC",
            requires_completion=True,
            repeat_interval_minutes=30,
        )
        return message

    bot.send_message = send_then_update

    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "sent_unrecorded"
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    with database_module.get_connection() as connection:
        status = connection.execute(
            "SELECT status FROM reminder_completion_occurrences"
        ).fetchone()[0]
    assert status == "cancelled"


def test_delete_during_send_keeps_parent_deleted_and_deletes_extra_message(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    original_send = bot.send_message

    async def send_then_delete(**kwargs):
        message = await original_send(**kwargs)
        assert delete_active_reminder_for_chat_in_db(reminder_id, 100) is True
        return message

    bot.send_message = send_then_delete

    result = asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )

    assert result == "sent_unrecorded"
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    with database_module.get_connection() as connection:
        parent_status = connection.execute(
            "SELECT status FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()[0]
    assert parent_status == "deleted"


def test_callback_marks_current_message_and_removes_keyboard(
    monkeypatch, tmp_path, publication_clock, caplog: pytest.LogCaptureFixture
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )
    with database_module.get_connection() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM reminder_message_deletion_queue"
            ).fetchone()[0]
            == 0
        )

    publication_clock.current = bot.sent_at + timedelta(minutes=12, seconds=59)
    with caplog.at_level(logging.INFO, logger="app.completion_service"):
        result = asyncio.run(
            process_completion_callback(
                bot,
                occurrence_id=1,
                chat_id=100,
                callback_message_id=10,
                callback_message_sent_at=bot.sent_at,
                user_id=200,
                display_name="Участник",
            )
        )

    assert result == "Выполнено."
    assert bot.edited_text == [
        {
            "chat_id": 100,
            "message_id": 10,
            "text": "Проверить релиз\n\n✅ Выполнено 18 июля в 15:12",
            "reply_markup": None,
        }
    ]
    assert "Completion occurrence completed" in caplog.text
    assert "user_id=" not in caplog.text
    with database_module.get_connection() as connection:
        completed = dict(
            connection.execute(
                "SELECT * FROM reminder_completion_occurrences"
            ).fetchone()
        )
    assert completed["status"] == "completed"

    publication_clock.current += timedelta(minutes=10)
    repeated = asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=1,
            chat_id=100,
            callback_message_id=10,
            callback_message_sent_at=bot.sent_at,
            user_id=300,
            display_name="Другой участник",
        )
    )

    assert repeated == "Это напоминание уже выполнено."
    assert bot.edited_markup == [
        {
            "chat_id": 100,
            "message_id": 10,
            "reply_markup": None,
        }
    ]
    assert len(bot.edited_text) == 1
    assert len(bot.sent) == 1
    with database_module.get_connection() as connection:
        assert (
            dict(
                connection.execute(
                    "SELECT * FROM reminder_completion_occurrences"
                ).fetchone()
            )
            == completed
        )


def test_completion_with_auto_delete_edits_and_deletes_original_from_send_time(
    monkeypatch, tmp_path, publication_clock
) -> None:
    from app import scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "datetime", publication_clock)
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )
    assert queued_deletions() == []
    reminder_sent_at = bot.sent_at
    bot.sent_at += timedelta(minutes=5)
    publication_clock.current = bot.sent_at
    result = asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=1,
            chat_id=100,
            callback_message_id=10,
            callback_message_sent_at=reminder_sent_at,
            user_id=200,
            display_name="Участник",
        )
    )

    assert result == "Выполнено."
    assert len(bot.sent) == 1
    assert bot.edited_text == [
        {
            "chat_id": 100,
            "message_id": 10,
            "text": "Проверить релиз\n\n✅ Выполнено 18 июля в 15:05",
            "reply_markup": None,
        }
    ]
    occurrence = read_completion_occurrence(1)
    assert occurrence["status"] == "completed"
    assert occurrence["completion_delivery_status"] == "edited"
    assert occurrence["current_message_id"] == occurrence["completion_message_id"] == 10
    assert occurrence["current_message_sent_at_utc"] == reminder_sent_at.isoformat()
    assert get_active_reminder_from_db(reminder_id)["last_sent_at_utc"] == (
        reminder_sent_at.isoformat(timespec="seconds")
    )
    due = reminder_sent_at + timedelta(hours=47, minutes=45)
    assert queued_deletions() == [(10, reminder_sent_at.isoformat(), due.isoformat())]
    publication_clock.current = due - timedelta(seconds=1)
    asyncio.run(scheduler_module.cleanup_reminder_message_deletion_queue(bot))
    assert bot.deleted == []
    publication_clock.current = due
    asyncio.run(scheduler_module.cleanup_reminder_message_deletion_queue(bot))
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    assert queued_deletions() == []


def test_auto_delete_completion_is_confirmed_while_publication_is_pending(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    claim = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )

    result = complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=100,
        callback_message_id=50,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )

    assert result["outcome"] == "completing"
    reminder = build_reminder_read_data(
        database_module.get_reminder_from_db(reminder_id)
    )
    assert reminder.awaiting_completion is False
    occurrence = read_completion_occurrence(claim["occurrence_id"])
    assert occurrence["completed_by_user_id"] == 200
    assert occurrence["completed_at_utc"] == "2026-07-18T09:01:00+00:00"
    assert occurrence["next_repeat_at_utc"] is None
    response = asyncio.run(
        claim_completion_callback(
            occurrence_id=claim["occurrence_id"],
            chat_id=100,
            callback_message_id=50,
            callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
            user_id=200,
            display_name="Участник",
        )
    )
    assert response["response_text"] == "Это напоминание уже выполнено."
    assert response["action"] == "none"
    assert queued_deletions() == [ORIGINAL_DELETION]


def test_completion_and_auto_delete_are_committed_together(monkeypatch, tmp_path):
    reminder_id = prepare_database(monkeypatch, tmp_path, delete_after_two_days=True)
    occurrence_id = claim_occurrence(reminder_id)["occurrence_id"]
    before = dict(read_completion_occurrence(occurrence_id))
    sent_at = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    enqueue = database_module._enqueue_reminder_message_deletion

    def fail_after_enqueue(*args, **kwargs):
        assert enqueue(*args, **kwargs)
        raise sqlite3.OperationalError("simulated queue failure")

    monkeypatch.setattr(
        database_module, "_enqueue_reminder_message_deletion", fail_after_enqueue
    )
    with pytest.raises(sqlite3.OperationalError, match="simulated queue failure"):
        complete_completion_occurrence(
            occurrence_id=occurrence_id,
            chat_id=100,
            callback_message_id=50,
            callback_message_sent_at=sent_at,
            user_id=200,
            display_name="Участник",
            completed_at=sent_at + timedelta(minutes=1),
        )
    assert dict(read_completion_occurrence(occurrence_id)) == before
    assert queued_deletions() == []


@pytest.mark.parametrize("error_kind", ["temporary", "forbidden"])
def test_failed_edit_uses_confirmed_schedule_without_resending(
    monkeypatch, tmp_path, publication_clock, error_kind
) -> None:
    reminder_id, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )
    attempted_at = []

    class FailingPublicationBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            self.edited_text.append(kwargs)
            attempted_at.append(publication_clock.current)
            if error_kind == "forbidden":
                raise TelegramForbiddenError(
                    method=EditMessageText(**kwargs),
                    message="Forbidden",
                )
            raise RuntimeError("temporary network failure")

    bot = FailingPublicationBot()
    planned_attempts = [
        "2026-07-18T09:01:00+00:00",
        "2026-07-18T09:02:00+00:00",
        "2026-07-18T09:11:00+00:00",
        "2026-07-18T10:01:00+00:00",
    ]
    for index, scheduled_at in enumerate(planned_attempts):
        publication_clock.current = datetime.fromisoformat(scheduled_at)
        if index == 0:
            assert (
                asyncio.run(publish_completion_occurrence(bot, occurrence_id))
                == "publication_rescheduled"
            )
        else:
            asyncio.run(process_due_completion_occurrences(bot))
        assert len(attempted_at) == index + 1
        occurrence = read_completion_occurrence(occurrence_id)
        assert occurrence["next_repeat_at_utc"] is None
        assert occurrence["completion_last_error"] is None
        assert occurrence["completion_claim_token"] is None
        assert occurrence["completion_claimed_at_utc"] is None
        if index < 3:
            assert occurrence["status"] == "completing"
            next_attempt = planned_attempts[index + 1]
            assert occurrence["completion_next_attempt_at_utc"] == next_attempt
            publication_clock.current = datetime.fromisoformat(
                next_attempt
            ) - timedelta(seconds=1)
            asyncio.run(process_due_completion_occurrences(bot))
            assert len(attempted_at) == index + 1

    assert attempted_at == [datetime.fromisoformat(value) for value in planned_attempts]
    assert bot.sent == []
    assert bot.edited_text == [ONCE_COMPLETION_EDIT] * 4
    assert bot.edited_markup == []
    assert bot.deleted == []
    assert occurrence["status"] == "completed"
    assert occurrence["completion_delivery_status"] is None
    assert occurrence["completion_message_id"] is None
    assert occurrence["completion_next_attempt_at_utc"] is None
    assert occurrence["completion_attempts"] == 0
    assert occurrence["current_message_id"] == 50
    assert occurrence["completed_at_utc"] == "2026-07-18T09:01:00+00:00"
    assert occurrence["completed_by_user_id"] == 200
    with database_module.get_connection() as connection:
        assert (
            connection.execute(
                "SELECT status FROM reminders WHERE id = ?", (reminder_id,)
            ).fetchone()[0]
            == "sent"
        )
    assert queued_deletions() == [ORIGINAL_DELETION]
    publication_clock.current = datetime(2026, 7, 19, 10, 1, tzinfo=UTC)
    asyncio.run(process_due_completion_occurrences(bot))
    response = asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=occurrence_id,
            chat_id=100,
            callback_message_id=50,
            callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
            user_id=300,
            display_name="Другой участник",
        )
    )
    assert response == "Это напоминание уже выполнено."
    assert dict(read_completion_occurrence(occurrence_id)) == dict(occurrence)
    assert bot.sent == bot.edited_markup == bot.deleted == []
    assert bot.edited_text == [ONCE_COMPLETION_EDIT] * 4
    assert len(attempted_at) == 4


def test_legacy_checkpoint_recovery_finalizes_without_resending(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    claim = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )
    complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=100,
        callback_message_id=50,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminder_completion_occurrences SET completion_attempts = 10, "
            "completion_last_error = 'legacy delivery error' WHERE id = ?",
            (claim["occurrence_id"],),
        )
    publication_claim = claim_completion_publication(
        occurrence_id=claim["occurrence_id"],
        claim_token="publication-1",
        now=datetime.now(UTC),
        stale_before=datetime.now(UTC) - timedelta(minutes=2),
    )
    assert publication_claim["outcome"] == "claimed"
    simulate_legacy_publication(claim["occurrence_id"])
    before_checkpoint = dict(read_completion_occurrence(claim["occurrence_id"]))
    assert (
        checkpoint_completion_message(
            occurrence_id=claim["occurrence_id"],
            claim_token="foreign-publication",
            message_id=99,
            sent_at=datetime(2026, 7, 18, 9, 2, tzinfo=UTC),
        )
        == "stale"
    )
    with database_module.get_connection() as connection:
        after_rejected_checkpoint = dict(
            connection.execute(
                "SELECT * FROM reminder_completion_occurrences"
            ).fetchone()
        )
    assert after_rejected_checkpoint == before_checkpoint
    assert (
        checkpoint_completion_message(
            occurrence_id=claim["occurrence_id"],
            claim_token="publication-1",
            message_id=88,
            sent_at=datetime(2026, 7, 18, 9, 2, tzinfo=UTC),
        )
        == "checkpointed"
    )
    bot = FakeBot()

    asyncio.run(process_due_completion_occurrences(bot))

    assert bot.sent == bot.edited_text == []
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT status, completion_message_id FROM reminder_completion_occurrences"
        ).fetchone()
    assert tuple(occurrence) == ("completed", 88)
    completed = read_completion_occurrence(claim["occurrence_id"])
    assert completed["completion_attempts"] == 0
    assert completed["completion_last_error"] is None
    assert completed["completion_delivery_status"] == "sent"
    assert [row[0] for row in queued_deletions()] == [50, 88]


def test_legacy_finalization_queue_rolls_back_as_one_transaction(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    claim = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )
    complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=100,
        callback_message_id=50,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )
    claim_completion_publication(
        occurrence_id=claim["occurrence_id"],
        claim_token="publication-1",
        now=datetime.now(UTC),
        stale_before=datetime.now(UTC) - timedelta(minutes=2),
    )
    simulate_legacy_publication(claim["occurrence_id"])
    checkpoint_completion_message(
        occurrence_id=claim["occurrence_id"],
        claim_token="publication-1",
        message_id=88,
        sent_at=datetime(2026, 7, 18, 9, 2, tzinfo=UTC),
    )
    assert queued_deletions() == []
    original_enqueue = database_module._enqueue_reminder_message_deletion
    calls = 0

    def fail_second_enqueue(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise sqlite3.OperationalError("simulated queue failure")
        return original_enqueue(*args, **kwargs)

    monkeypatch.setattr(
        database_module,
        "_enqueue_reminder_message_deletion",
        fail_second_enqueue,
    )

    with pytest.raises(sqlite3.OperationalError, match="simulated queue failure"):
        finalize_completion_publication(
            occurrence_id=claim["occurrence_id"],
            claim_token="publication-1",
            now=datetime.now(UTC),
        )

    with database_module.get_connection() as connection:
        status = connection.execute(
            "SELECT status FROM reminder_completion_occurrences"
        ).fetchone()[0]
        queue_count = connection.execute(
            "SELECT COUNT(*) FROM reminder_message_deletion_queue"
        ).fetchone()[0]
    assert status == "completing"
    assert queue_count == 0


def test_new_planned_occurrence_can_activate_while_old_one_completes(
    monkeypatch, tmp_path, publication_clock
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    older = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=older["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )
    complete_completion_occurrence(
        occurrence_id=older["occurrence_id"],
        chat_id=100,
        callback_message_id=50,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )

    async def fail_first_publication(**kwargs):
        raise RuntimeError("temporary network failure")

    failing_bot = FakeBot()
    failing_bot.edit_message_text = fail_first_publication
    assert (
        asyncio.run(publish_completion_occurrence(failing_bot, older["occurrence_id"]))
        == "publication_rescheduled"
    )
    newer = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 10, 0, tzinfo=UTC),
        rendered_text="Новое срабатывание",
        claim_token="claim-newer",
        now=datetime(2026, 7, 18, 10, 1, tzinfo=UTC),
        stale_before=datetime(2026, 7, 18, 9, 59, tzinfo=UTC),
    )
    assert (
        activate_claimed_completion_occurrence(
            occurrence_id=newer["occurrence_id"],
            claim_token="claim-newer",
            message_id=90,
            sent_at=datetime(2026, 7, 18, 10, 1, tzinfo=UTC),
        )["outcome"]
        == "activated"
    )

    publication_clock.current = datetime(2026, 7, 18, 10, 1, tzinfo=UTC)
    bot = FakeBot()
    bot.sent_at = publication_clock.current
    asyncio.run(publish_completion_occurrence(bot, older["occurrence_id"]))
    assert bot.sent == []
    assert [edit["message_id"] for edit in bot.edited_text] == [50]

    with database_module.get_connection() as connection:
        occurrences = connection.execute(
            """
            SELECT scheduled_for_utc, status
            FROM reminder_completion_occurrences
            ORDER BY scheduled_for_utc
            """
        ).fetchall()
        watermark = connection.execute(
            "SELECT last_handled_scheduled_for_utc FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()[0]
    assert [tuple(row) for row in occurrences] == [
        ("2026-07-18T08:00:00+00:00", "completed"),
        ("2026-07-18T10:00:00+00:00", "active"),
    ]
    assert watermark == "2026-07-18T10:00:00+00:00"
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    assert reminder.awaiting_completion is True


def test_old_callback_copy_and_current_message_are_both_queued(
    monkeypatch, tmp_path, publication_clock
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    claim = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )
    bot = FakeBot()
    bot.next_message_id = 60

    asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=claim["occurrence_id"],
            chat_id=100,
            callback_message_id=40,
            callback_message_sent_at=datetime(2026, 7, 18, 8, 30, tzinfo=UTC),
            user_id=200,
            display_name="Участник",
        )
    )

    assert bot.sent == []
    assert [edit["message_id"] for edit in bot.edited_text] == [50]
    assert queued_deletions() == [
        (40, "2026-07-18T08:30:00+00:00", publication_clock.current.isoformat()),
        ORIGINAL_DELETION,
    ]
    assert get_active_reminder_from_db(reminder_id)["last_sent_at_utc"] == (
        "2026-07-18T09:00:00+00:00"
    )


@pytest.mark.parametrize("is_repeat", [False, True], ids=["initial", "repeat"])
@pytest.mark.parametrize("edited", [False, True], ids=["current", "edited"])
def test_forwarded_callback_before_send_commit_keeps_actual_telegram_send_time(
    monkeypatch, tmp_path, is_repeat, edited
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    occurrence_id = claim_occurrence(reminder_id)["occurrence_id"]
    first_sent = datetime(2026, 7, 18, 9, 0, tzinfo=UTC)
    if is_repeat:
        activate_claimed_completion_occurrence(
            occurrence_id=occurrence_id,
            claim_token="claim-1",
            message_id=50,
            sent_at=first_sent,
        )
    sent_at = first_sent + timedelta(hours=1)
    forwarded_at = sent_at + timedelta(seconds=10)
    result = complete_completion_occurrence(
        occurrence_id=occurrence_id,
        chat_id=100,
        callback_message_id=70,
        callback_message_sent_at=forwarded_at,
        user_id=200,
        display_name="Участник",
        completed_at=forwarded_at + timedelta(seconds=1),
    )
    assert result["outcome"] == "completed"
    previous = first_sent.isoformat() if is_repeat else None
    assert get_active_reminder_from_db(reminder_id)["last_sent_at_utc"] == previous
    if edited:
        assert update_reminder_in_db(
            reminder_id=reminder_id,
            chat_id=100,
            reminder_text="Новый текст",
            schedule_type="every_days",
            start_at=first_sent,
            interval_days=1,
            requires_completion=True,
            repeat_interval_minutes=60,
            timezone="UTC",
            expected_revision=1,
        )

    if is_repeat:
        assert not database_module.replace_active_completion_message(
            occurrence_id=occurrence_id,
            expected_message_id=50,
            new_message_id=60,
            sent_at=sent_at,
            next_repeat_at=sent_at + timedelta(hours=1),
        )
    else:
        activation = activate_claimed_completion_occurrence(
            occurrence_id=occurrence_id,
            claim_token="claim-1",
            message_id=60,
            sent_at=sent_at,
        )
        assert activation["outcome"] == "completed_other"
    assert get_active_reminder_from_db(reminder_id)["last_sent_at_utc"] == (
        previous if edited else sent_at.isoformat()
    )


@pytest.mark.parametrize("operation", ["update", "delete"])
@pytest.mark.parametrize("legacy", [False, True])
def test_update_or_delete_cancels_completing_and_preserves_cleanup(
    monkeypatch, tmp_path, operation, legacy
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    claim = claim_occurrence(reminder_id)
    activate_claimed_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        claim_token="claim-1",
        message_id=50,
        sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
    )
    complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=100,
        callback_message_id=50,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )
    claim_completion_publication(
        occurrence_id=claim["occurrence_id"],
        claim_token="publication-1",
        now=datetime.now(UTC),
        stale_before=datetime.now(UTC) - timedelta(minutes=2),
    )
    if legacy:
        simulate_legacy_publication(claim["occurrence_id"])
    checkpoint_completion_message(
        occurrence_id=claim["occurrence_id"],
        claim_token="publication-1",
        message_id=88 if legacy else 50,
        sent_at=datetime(2026, 7, 18, 9, 2 if legacy else 0, tzinfo=UTC),
    )

    if operation == "update":
        assert update_reminder_in_db(
            reminder_id=reminder_id,
            chat_id=100,
            reminder_text="Новый текст",
            schedule_type="every_days",
            start_at=datetime(2026, 7, 19, 12, 0),
            interval_days=1,
            timezone="UTC",
            requires_completion=True,
            repeat_interval_minutes=30,
        )
    else:
        assert delete_active_reminder_for_chat_in_db(reminder_id, 100)

    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT status, completion_claim_token FROM reminder_completion_occurrences"
        ).fetchone()
    assert tuple(occurrence) == ("cancelled", None)
    if legacy:
        assert [row[0] for row in queued_deletions()] == [88]
    else:
        assert queued_deletions() == [ORIGINAL_DELETION]


def test_final_publication_retry_after_does_not_resume_repeats(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))

    class RetryFinalBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            self.edited_text.append(kwargs)
            raise TelegramRetryAfter(
                method=EditMessageText(**kwargs),
                message="Too Many Requests",
                retry_after=600,
            )

    bot = RetryFinalBot()
    asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )
    before = datetime.now(UTC)
    asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=1,
            chat_id=100,
            callback_message_id=10,
            callback_message_sent_at=bot.sent_at,
            user_id=200,
            display_name="Участник",
        )
    )

    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT * FROM reminder_completion_occurrences"
        ).fetchone()
    retry_at = datetime.fromisoformat(occurrence["completion_next_attempt_at_utc"])
    assert len(bot.sent) == 1
    assert [edit["message_id"] for edit in bot.edited_text] == [10]
    assert occurrence["status"] == "completing"
    assert occurrence["completion_claim_token"] is None
    assert occurrence["next_repeat_at_utc"] is None
    assert retry_at >= before + timedelta(seconds=599)


@pytest.mark.parametrize("legacy_active_parent", [False, True])
def test_publication_retry_survives_restart_without_repeating_once_reminder(
    monkeypatch, tmp_path, publication_clock, legacy_active_parent
) -> None:
    from app import scheduler as scheduler_module

    reminder_id, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )

    class FailingPublicationBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            self.edited_text.append(kwargs)
            raise RuntimeError("temporary network failure")

    first_bot = FailingPublicationBot()
    assert (
        asyncio.run(publish_completion_occurrence(first_bot, occurrence_id))
        == "publication_rescheduled"
    )
    assert (
        read_completion_occurrence(occurrence_id)["completion_next_attempt_at_utc"]
        == "2026-07-18T09:02:00+00:00"
    )
    if legacy_active_parent:
        # Older versions kept confirmed once reminders active until publication.
        with database_module.get_connection() as connection:
            connection.execute(
                "UPDATE reminders SET status = 'active' WHERE id = ?",
                (reminder_id,),
            )

    # Restore from the same database after the +1 and +10 minute slots passed.
    publication_clock.current = datetime(2026, 7, 18, 9, 20, tzinfo=UTC)
    database_module.init_db()
    restarted_bot = FailingPublicationBot()
    monkeypatch.setattr(scheduler_module, "datetime", publication_clock)
    monkeypatch.setattr(
        scheduler_module,
        "scheduler",
        SimpleNamespace(
            add_job=lambda *args, **kwargs: None, get_job=lambda job_id: None
        ),
    )
    asyncio.run(scheduler_module.restore_active_reminders(restarted_bot))
    assert restarted_bot.sent == restarted_bot.edited_text == []
    assert (
        get_active_reminder_from_db(reminder_id) is not None
    ) is legacy_active_parent
    reminder = build_reminder_read_data(
        database_module.get_reminder_from_db(reminder_id)
    )
    assert reminder.awaiting_completion is False
    assert reminder.last_handled_scheduled_for_utc == datetime(
        2026, 7, 18, 9, 0, tzinfo=UTC
    )

    asyncio.run(process_due_completion_occurrences(restarted_bot))
    assert restarted_bot.sent == []
    assert restarted_bot.edited_text == [ONCE_COMPLETION_EDIT]
    assert (
        read_completion_occurrence(occurrence_id)["completion_next_attempt_at_utc"]
        == "2026-07-18T10:01:00+00:00"
    )
    asyncio.run(process_due_completion_occurrences(restarted_bot))
    assert len(restarted_bot.edited_text) == 1
    publication_clock.current = datetime(2026, 7, 18, 10, 1, tzinfo=UTC)
    asyncio.run(process_due_completion_occurrences(restarted_bot))
    assert restarted_bot.edited_text == [ONCE_COMPLETION_EDIT] * 2
    assert read_completion_occurrence(occurrence_id)["status"] == "completed"
    assert restarted_bot.sent == []
    assert restarted_bot.edited_markup == []
    assert restarted_bot.deleted == []


@pytest.mark.parametrize(
    ("retry_after", "first_retry", "second_retry"),
    [
        (5, "2026-07-18T09:02:00+00:00", "2026-07-18T09:11:00+00:00"),
        (600, "2026-07-18T09:11:00+00:00", "2026-07-18T10:01:00+00:00"),
        (7200, "2026-07-18T11:01:00+00:00", None),
    ],
)
def test_publication_retry_after_preserves_deadline_through_restart(
    monkeypatch, tmp_path, publication_clock, retry_after, first_retry, second_retry
) -> None:
    _, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )

    class RateLimitedBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            self.edited_text.append(kwargs)
            raise TelegramRetryAfter(
                method=EditMessageText(**kwargs),
                message="Too Many Requests",
                retry_after=retry_after,
            )

    bot = RateLimitedBot()
    assert (
        asyncio.run(publish_completion_occurrence(bot, occurrence_id))
        == "publication_rescheduled"
    )
    assert (
        read_completion_occurrence(occurrence_id)["completion_next_attempt_at_utc"]
        == first_retry
    )

    database_module.init_db()
    restarted_bot = RateLimitedBot()
    publication_clock.current = datetime.fromisoformat(first_retry) - timedelta(
        seconds=1
    )
    asyncio.run(process_due_completion_occurrences(restarted_bot))
    assert restarted_bot.sent == restarted_bot.edited_text == []
    publication_clock.current = datetime.fromisoformat(first_retry)
    asyncio.run(process_due_completion_occurrences(restarted_bot))
    assert restarted_bot.edited_text == [ONCE_COMPLETION_EDIT]
    occurrence = read_completion_occurrence(occurrence_id)
    assert occurrence["completion_next_attempt_at_utc"] == second_retry
    assert occurrence["status"] == ("completing" if second_retry else "completed")
    assert occurrence["completion_attempts"] == (2 if second_retry else 0)
    assert occurrence["completion_last_error"] is None
    assert occurrence["next_repeat_at_utc"] is None
    assert restarted_bot.sent == []
    assert restarted_bot.edited_markup == []
    assert restarted_bot.deleted == []
    if second_retry is None:
        publication_clock.current = datetime(2026, 7, 19, 12, 0, tzinfo=UTC)
        asyncio.run(process_due_completion_occurrences(restarted_bot))
        assert restarted_bot.sent == []
        assert len(restarted_bot.edited_text) == 1
        assert occurrence["completion_delivery_status"] is None


@pytest.mark.parametrize("legacy", [False, True])
def test_successful_edit_retry_keeps_original_deletion_schedule(
    monkeypatch, tmp_path, publication_clock, legacy
) -> None:
    reminder_id, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )
    if legacy:
        simulate_legacy_publication(occurrence_id)
        assert queued_deletions() == []

    class FailingPublicationBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            raise RuntimeError("temporary network failure")

    assert (
        asyncio.run(
            publish_completion_occurrence(FailingPublicationBot(), occurrence_id)
        )
        == "publication_rescheduled"
    )
    assert queued_deletions() == [ORIGINAL_DELETION]

    publication_clock.current = datetime(2026, 7, 18, 9, 2, tzinfo=UTC)
    bot = FakeBot()
    bot.sent_at = publication_clock.current
    bot.next_message_id = 60
    asyncio.run(process_due_completion_occurrences(bot))

    assert bot.sent == []
    assert bot.edited_text == [ONCE_COMPLETION_EDIT]
    occurrence = read_completion_occurrence(occurrence_id)
    assert occurrence["status"] == "completed"
    assert occurrence["current_message_id"] == 50
    assert occurrence["completion_delivery_status"] == "edited"
    assert occurrence["completion_attempts"] == 0
    assert occurrence["completion_last_error"] is None
    assert occurrence["completion_next_attempt_at_utc"] is None
    assert database_module.get_reminder_from_db(reminder_id)["status"] == "sent"
    assert queued_deletions() == [ORIGINAL_DELETION]


@pytest.mark.parametrize("retry_offsets", [(3, 10, 60), (60,)])
def test_crashes_before_publication_checkpoint_consume_durable_attempt_budget(
    monkeypatch, tmp_path, publication_clock, retry_offsets
) -> None:
    _, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )

    class SimulatedProcessCrash(BaseException):
        pass

    def crash_before_checkpoint(**kwargs):
        raise SimulatedProcessCrash()

    monkeypatch.setattr(
        completion_service_module,
        "checkpoint_completion_message",
        crash_before_checkpoint,
    )
    completed_at = publication_clock.current
    attempted_bots = []
    for offset in (0, *retry_offsets):
        publication_clock.current = completed_at + timedelta(minutes=offset)
        database_module.init_db()
        bot = FakeBot()
        bot.sent_at = publication_clock.current
        with pytest.raises(SimulatedProcessCrash):
            asyncio.run(publish_completion_occurrence(bot, occurrence_id))
        attempted_bots.append(bot)
        occurrence = read_completion_occurrence(occurrence_id)
        assert occurrence["completion_attempts"] == len(attempted_bots)
        assert occurrence["completion_message_id"] is None
        assert occurrence["status"] == "completing"

        if offset < 60:
            # A fresh claim protects the current sender, even at the +1 slot.
            publication_clock.current += timedelta(minutes=1)
            waiting_bot = FakeBot()
            asyncio.run(process_due_completion_occurrences(waiting_bot))
            assert waiting_bot.sent == waiting_bot.edited_text == []
        if offset in (3, 10):
            # Expiring the claim alone does not open another publication slot.
            next_offset = 10 if offset == 3 else 60
            publication_clock.current = completed_at + timedelta(
                minutes=next_offset, seconds=-1
            )
            database_module.init_db()
            asyncio.run(process_due_completion_occurrences(waiting_bot))
            assert waiting_bot.sent == waiting_bot.edited_text == []
            assert read_completion_occurrence(occurrence_id)[
                "completion_attempts"
            ] == len(attempted_bots)

    publication_clock.current = completed_at + timedelta(minutes=62)
    database_module.init_db()
    final_bot = FakeBot()
    assert (
        asyncio.run(publish_completion_occurrence(final_bot, occurrence_id))
        == "completed"
    )
    assert len(attempted_bots) == 1 + len(retry_offsets)
    assert all(bot.edited_text == [ONCE_COMPLETION_EDIT] for bot in attempted_bots)
    assert all(bot.sent == bot.deleted == [] for bot in attempted_bots)
    assert final_bot.sent == []
    assert final_bot.edited_text == []
    assert final_bot.edited_markup == []
    assert final_bot.deleted == []
    occurrence = read_completion_occurrence(occurrence_id)
    assert occurrence["status"] == "completed"
    assert occurrence["completion_attempts"] == 0
    assert occurrence["completion_last_error"] is None
    assert occurrence["completion_delivery_status"] is None


def test_edit_after_lost_checkpoint_keeps_message_and_accepts_not_modified(
    monkeypatch, tmp_path, publication_clock
) -> None:
    _, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )

    def fail_checkpoint(**kwargs):
        raise sqlite3.OperationalError("simulated checkpoint failure")

    class AlreadyEditedBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            self.edited_text.append(kwargs)
            raise TelegramBadRequest(
                method=EditMessageText(**kwargs),
                message="Bad Request: message is not modified",
            )

    bot = FakeBot()
    with monkeypatch.context() as patch:
        patch.setattr(
            completion_service_module, "checkpoint_completion_message", fail_checkpoint
        )
        assert (
            asyncio.run(publish_completion_occurrence(bot, occurrence_id))
            == "edit_unrecorded"
        )
    assert bot.edited_text == [ONCE_COMPLETION_EDIT]
    assert bot.sent == bot.deleted == []
    publication_clock.current += timedelta(minutes=3)
    restarted = AlreadyEditedBot()
    asyncio.run(process_due_completion_occurrences(restarted))
    assert restarted.edited_text == [ONCE_COMPLETION_EDIT]
    assert restarted.sent == restarted.deleted == []
    assert read_completion_occurrence(occurrence_id)["status"] == "completed"
    assert queued_deletions() == [ORIGINAL_DELETION]


def test_late_publication_checkpoint_finishes_before_next_retry_slot(
    monkeypatch, tmp_path, publication_clock
) -> None:
    _, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )
    completed_at = publication_clock.current
    claimed_at = completed_at + timedelta(minutes=3)
    claim = claim_completion_publication(
        occurrence_id=occurrence_id,
        claim_token="slow-publisher",
        now=claimed_at,
        stale_before=claimed_at - timedelta(minutes=2),
    )
    assert claim["outcome"] == "claimed"
    publication_clock.current = completed_at + timedelta(minutes=5)
    bot = FakeBot()
    asyncio.run(process_due_completion_occurrences(bot))
    assert bot.sent == bot.edited_text == []
    assert (
        read_completion_occurrence(occurrence_id)["completion_next_attempt_at_utc"]
        == "2026-07-18T09:11:00+00:00"
    )
    assert (
        checkpoint_completion_message(
            occurrence_id=occurrence_id,
            claim_token="slow-publisher",
            message_id=50,
            sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        )
        == "checkpointed"
    )
    asyncio.run(process_due_completion_occurrences(bot))
    assert bot.sent == bot.edited_text == []
    occurrence = read_completion_occurrence(occurrence_id)
    assert occurrence["status"] == "completed"
    assert occurrence["current_message_id"] == 50
    assert queued_deletions() == [ORIGINAL_DELETION]


@pytest.mark.parametrize(
    "stage", ["claim", "successful_finalization", "failed_finalization"]
)
@pytest.mark.parametrize(
    "parent_change", ["deleted", "stale_revision", "other_type", "unconfirmed"]
)
def test_sent_once_publication_still_requires_confirmed_current_parent(
    monkeypatch, tmp_path, publication_clock, stage, parent_change
) -> None:
    reminder_id, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )
    if stage != "claim":
        claim_completion_publication(
            occurrence_id=occurrence_id,
            claim_token="publication-1",
            now=publication_clock.current,
            stale_before=publication_clock.current - timedelta(minutes=2),
        )
        if stage == "successful_finalization":
            checkpoint_completion_message(
                occurrence_id=occurrence_id,
                claim_token="publication-1",
                message_id=50,
                sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
            )
    with database_module.get_connection() as connection:
        if parent_change == "deleted":
            connection.execute(
                "UPDATE reminders SET status = 'deleted' WHERE id = ?", (reminder_id,)
            )
        elif parent_change == "stale_revision":
            connection.execute(
                "UPDATE reminders SET revision = revision + 1 WHERE id = ?",
                (reminder_id,),
            )
        elif parent_change == "other_type":
            connection.execute(
                "UPDATE reminders SET schedule_type = 'every_days', interval_days = 1 WHERE id = ?",
                (reminder_id,),
            )
        else:
            connection.execute(
                "UPDATE reminder_completion_occurrences SET completed_at_utc = NULL WHERE id = ?",
                (occurrence_id,),
            )
    before = dict(read_completion_occurrence(occurrence_id))

    if stage == "claim":
        bot = FakeBot()
        assert (
            asyncio.run(publish_completion_occurrence(bot, occurrence_id)) == "inactive"
        )
        assert bot.sent == bot.edited_text == []
    else:
        finalize = (
            finalize_completion_publication
            if stage == "successful_finalization"
            else database_module.finalize_failed_completion_publication
        )
        assert not finalize(
            occurrence_id=occurrence_id,
            claim_token="publication-1",
            now=publication_clock.current,
        )
    assert dict(read_completion_occurrence(occurrence_id)) == before
    assert queued_deletions() == [ORIGINAL_DELETION]


@pytest.mark.parametrize("previous_attempts", [4, 9])
def test_old_publication_attempt_limit_finishes_without_another_send(
    monkeypatch, tmp_path, publication_clock, previous_attempts
) -> None:
    _, occurrence_id = prepare_pending_publication(
        monkeypatch, tmp_path, clock=publication_clock
    )
    with database_module.get_connection() as connection:
        connection.execute(
            "UPDATE reminder_completion_occurrences SET completion_attempts = ?, "
            "completion_last_error = 'legacy delivery error' WHERE id = ?",
            (previous_attempts, occurrence_id),
        )
    bot = FakeBot()
    assert asyncio.run(publish_completion_occurrence(bot, occurrence_id)) == "completed"
    occurrence = read_completion_occurrence(occurrence_id)
    assert occurrence["status"] == "completed"
    assert occurrence["completion_attempts"] == 0
    assert occurrence["completion_last_error"] is None
    assert occurrence["completion_delivery_status"] is None
    assert occurrence["completion_next_attempt_at_utc"] is None
    assert bot.sent == []
    assert bot.edited_text == []
    assert bot.edited_markup == []
    assert bot.deleted == []
    assert queued_deletions() == [ORIGINAL_DELETION]


def test_parallel_completion_publishers_edit_original_once(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(
        monkeypatch,
        tmp_path,
        delete_after_two_days=True,
    )
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))

    class SlowFinalBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            await asyncio.sleep(0.05)
            return await super().edit_message_text(**kwargs)

    bot = SlowFinalBot()
    asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
            "Проверить релиз",
        )
    )
    complete_completion_occurrence(
        occurrence_id=1,
        chat_id=100,
        callback_message_id=10,
        callback_message_sent_at=bot.sent_at,
        user_id=200,
        display_name="Участник",
        completed_at=datetime.now(UTC),
    )

    async def publish_twice():
        return await asyncio.gather(
            publish_completion_occurrence(bot, 1),
            publish_completion_occurrence(bot, 1),
        )

    outcomes = asyncio.run(publish_twice())

    assert len(bot.sent) == 1
    assert [edit["message_id"] for edit in bot.edited_text] == [10]
    assert sorted(outcomes) == ["completed", "publication_in_progress"]
    with database_module.get_connection() as connection:
        occurrence = connection.execute(
            "SELECT status, completion_message_id FROM reminder_completion_occurrences"
        ).fetchone()
    assert tuple(occurrence) == ("completed", 10)


def test_fast_callback_marks_one_time_reminder_as_sent(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(database_module, "DB_PATH", tmp_path / "completion-once.db")
    database_module.init_db()
    reminder_id = create_reminder_in_db(
        chat_id=100,
        reminder_text="Закрыть задачу",
        schedule_type="once",
        start_at=datetime(2026, 7, 18, 12, 0),
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=60,
    )
    claim = claim_occurrence(reminder_id)

    result = complete_completion_occurrence(
        occurrence_id=claim["occurrence_id"],
        chat_id=100,
        callback_message_id=77,
        callback_message_sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        user_id=200,
        display_name="Участник",
        completed_at=datetime(2026, 7, 18, 9, 1, tzinfo=UTC),
    )

    assert result["outcome"] == "completed"
    with database_module.get_connection() as connection:
        status = connection.execute(
            "SELECT status FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()[0]
    assert status == "sent"


@pytest.mark.parametrize("auto_delete", [False, True])
def test_callback_falls_back_to_keyboard_removal_when_text_would_overflow(
    monkeypatch, tmp_path, auto_delete
) -> None:
    reminder_id = prepare_database(
        monkeypatch, tmp_path, delete_after_two_days=auto_delete
    )
    claim = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text="x" * 4090,
        claim_token="claim-long",
        now=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        stale_before=datetime(2026, 7, 18, 8, 58, tzinfo=UTC),
    )
    bot = FakeBot()

    result = asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=claim["occurrence_id"],
            chat_id=100,
            callback_message_id=77,
            callback_message_sent_at=bot.sent_at,
            user_id=200,
            display_name="Участник",
        )
    )

    assert result == "Выполнено."
    assert bot.edited_text == []
    assert bot.edited_markup == [
        {"chat_id": 100, "message_id": 77, "reply_markup": None}
    ]


def test_callback_edits_completed_text_at_exact_telegram_limit(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    rendered_text = "x" * (4096 - len("\n\n✅ Выполнено"))
    claim = claim_completion_occurrence_delivery(
        reminder_id=reminder_id,
        expected_revision=1,
        scheduled_for_utc=datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
        rendered_text=rendered_text,
        claim_token="claim-limit",
        now=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        stale_before=datetime(2026, 7, 18, 8, 58, tzinfo=UTC),
    )
    bot = FakeBot()

    result = asyncio.run(
        process_completion_callback(
            bot,
            occurrence_id=claim["occurrence_id"],
            chat_id=100,
            callback_message_id=77,
            callback_message_sent_at=bot.sent_at,
            user_id=200,
            display_name="Участник",
        )
    )

    assert result == "Выполнено."
    assert len(bot.edited_text[0]["text"]) == 4096
    assert bot.edited_text[0]["text"] == f"{rendered_text}\n\n✅ Выполнено"
    assert bot.edited_markup == []


def test_final_rendered_text_limit_is_checked_before_send(
    monkeypatch, tmp_path
) -> None:
    reminder_id = prepare_database(monkeypatch, tmp_path)
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()

    try:
        asyncio.run(
            deliver_completion_occurrence(
                bot,
                reminder,
                datetime(2026, 7, 18, 8, 0, tzinfo=UTC),
                f"Опоздавшее напоминание: {'x' * 4090}",
            )
        )
    except ValueError as error:
        assert str(error) == "Rendered completion reminder exceeds Telegram limit."
    else:
        raise AssertionError("Expected the final rendered text length check to fail.")

    assert bot.sent == []


@pytest.mark.parametrize(
    ("repeat_interval_minutes", "first_repeat_at", "second_repeat_at"),
    [
        (15, "2026-07-18T12:15:00+00:00", "2026-07-18T12:30:00+00:00"),
        (30, "2026-07-18T12:30:00+00:00", "2026-07-18T13:00:00+00:00"),
        (60, "2026-07-18T13:00:00+00:00", "2026-07-18T14:00:00+00:00"),
        (120, "2026-07-18T14:00:00+00:00", "2026-07-18T16:00:00+00:00"),
        (240, "2026-07-18T16:00:00+00:00", "2026-07-18T20:00:00+00:00"),
        (480, "2026-07-18T20:00:00+00:00", "2026-07-19T04:00:00+00:00"),
        (720, "2026-07-19T00:00:00+00:00", "2026-07-19T12:00:00+00:00"),
        (1440, "2026-07-19T12:00:00+00:00", "2026-07-20T12:00:00+00:00"),
    ],
    ids=["15m", "30m", "1h", "2h", "4h", "8h", "12h", "24h"],
)
def test_due_worker_repeats_at_selected_interval_and_deletes_previous(
    monkeypatch, tmp_path, repeat_interval_minutes, first_repeat_at, second_repeat_at
) -> None:
    class Clock(datetime):
        current = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    monkeypatch.setattr(completion_service_module, "datetime", Clock)
    monkeypatch.setattr(database_module, "datetime", Clock)
    reminder_id = prepare_database(
        monkeypatch, tmp_path, repeat_interval_minutes=repeat_interval_minutes
    )
    reminder = build_reminder_read_data(get_active_reminder_from_db(reminder_id))
    bot = FakeBot()
    bot.sent_at = Clock.current

    def run_worker_at(now):
        Clock.current = now
        bot.sent_at = now
        asyncio.run(process_due_completion_occurrences(bot))

    def get_message_and_next_repeat():
        with database_module.get_connection() as connection:
            return tuple(
                connection.execute(
                    """
                    SELECT current_message_id, next_repeat_at_utc
                    FROM reminder_completion_occurrences
                    """
                ).fetchone()
            )

    asyncio.run(
        deliver_completion_occurrence(
            bot,
            reminder,
            Clock.current,
            "Проверить релиз",
        )
    )
    assert get_message_and_next_repeat() == (10, first_repeat_at)

    first_due = datetime.fromisoformat(first_repeat_at)
    run_worker_at(first_due - timedelta(seconds=1))
    assert len(bot.sent) == 1
    assert bot.deleted == []
    assert get_message_and_next_repeat() == (10, first_repeat_at)

    run_worker_at(first_due)
    assert len(bot.sent) == 2
    assert bot.sent[0]["text"] == "🔔 Проверить релиз"
    assert bot.sent[1] == {**bot.sent[0], "text": "🔁 Проверить релиз"}
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    assert get_message_and_next_repeat() == (11, second_repeat_at)
    assert get_active_reminder_from_db(reminder_id)["last_sent_at_utc"] == (
        first_due.isoformat()
    )

    second_due = datetime.fromisoformat(second_repeat_at)
    run_worker_at(second_due - timedelta(seconds=1))
    assert len(bot.sent) == 2
    assert bot.deleted == [{"chat_id": 100, "message_id": 10}]
    assert get_message_and_next_repeat() == (11, second_repeat_at)

    run_worker_at(second_due)
    assert len(bot.sent) == 3
    assert bot.sent[2] == bot.sent[1]
    assert bot.deleted == [
        {"chat_id": 100, "message_id": 10},
        {"chat_id": 100, "message_id": 11},
    ]
    assert get_message_and_next_repeat()[0] == 12

    run_worker_at(second_due)
    assert len(bot.sent) == 3
    assert len(bot.deleted) == 2


def test_one_failed_occurrence_does_not_stop_worker_batch(
    monkeypatch, tmp_path
) -> None:
    first_reminder_id = prepare_database(monkeypatch, tmp_path)
    second_reminder_id = create_reminder_in_db(
        chat_id=200,
        reminder_text="Вторая задача",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 18, 12, 0),
        interval_days=1,
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=60,
    )
    for reminder_id, message_id in (
        (first_reminder_id, 50),
        (second_reminder_id, 60),
    ):
        claim = claim_occurrence(reminder_id, token=f"claim-{reminder_id}")
        activate_claimed_completion_occurrence(
            occurrence_id=claim["occurrence_id"],
            claim_token=f"claim-{reminder_id}",
            message_id=message_id,
            sent_at=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        )
    with database_module.get_connection() as connection:
        connection.execute(
            """
            UPDATE reminder_completion_occurrences
            SET next_repeat_at_utc = '2000-01-01T00:00:00+00:00'
            """
        )

    bot = FakeBot()
    bot.next_message_id = 100
    original_send = bot.send_message
    send_attempts = 0

    async def fail_first_send(**kwargs):
        nonlocal send_attempts
        send_attempts += 1
        if send_attempts == 1:
            raise RuntimeError("temporary send failure")
        return await original_send(**kwargs)

    bot.send_message = fail_first_send

    asyncio.run(process_due_completion_occurrences(bot))

    assert send_attempts == 2
    with database_module.get_connection() as connection:
        occurrences = connection.execute(
            """
            SELECT reminder_id, current_message_id, repeat_attempts
            FROM reminder_completion_occurrences
            ORDER BY reminder_id
            """
        ).fetchall()
    assert tuple(occurrences[0]) == (first_reminder_id, 50, 1)
    assert tuple(occurrences[1]) == (second_reminder_id, 100, 0)


def test_one_failed_pending_does_not_stop_worker_batch(monkeypatch, tmp_path) -> None:
    first_reminder_id = prepare_database(monkeypatch, tmp_path)
    second_reminder_id = create_reminder_in_db(
        chat_id=200,
        reminder_text="Вторая задача",
        schedule_type="every_days",
        start_at=datetime(2026, 7, 18, 12, 0),
        interval_days=1,
        timezone="UTC",
        requires_completion=True,
        repeat_interval_minutes=60,
    )
    claim_occurrence(first_reminder_id, token="claim-first")
    claim_occurrence(second_reminder_id, token="claim-second")
    with database_module.get_connection() as connection:
        connection.execute(
            """
            UPDATE reminder_completion_occurrences
            SET delivery_claimed_at_utc = '2000-01-01T00:00:00+00:00'
            """
        )

    processed_reminder_ids = []

    async def fail_first_delivery(
        bot,
        reminder,
        scheduled_for,
        rendered_text,
        **kwargs,
    ):
        processed_reminder_ids.append(reminder.id)
        if reminder.id == first_reminder_id:
            raise RuntimeError("broken pending occurrence")
        return "sent"

    monkeypatch.setattr(
        completion_service_module,
        "deliver_completion_occurrence",
        fail_first_delivery,
    )

    asyncio.run(process_due_completion_occurrences(FakeBot()))

    assert processed_reminder_ids == [first_reminder_id, second_reminder_id]
