import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import GetChatMember, SendMessage
import pytest

from app import database, membership_recovery as recovery

BOT_ID = 23
FIRST = {"chat_id": -101, "event_at_utc": "2026-12-01T00:00:00+00:00", "update_id": 8}
SECOND = {**FIRST, "chat_id": -102, "update_id": 9}
MEMBER = SimpleNamespace(status="member")
METHOD = GetChatMember(chat_id=FIRST["chat_id"], user_id=BOT_ID)


@pytest.fixture
def storage(monkeypatch):
    monkeypatch.setattr(recovery, "list_paused_reminder_chats", lambda: [FIRST, SECOND])
    resume = Mock(return_value=True)
    reconcile = AsyncMock()
    monkeypatch.setattr(recovery, "resume_chat_if_still_paused", resume)
    monkeypatch.setattr(recovery, "reconcile_chat_reminder_jobs", reconcile)
    return resume, reconcile


@pytest.mark.parametrize(
    "outcome",
    [
        SimpleNamespace(status="left"),
        SimpleNamespace(status="restricted", is_member=False),
        TelegramForbiddenError(method=METHOD, message="Forbidden"),
    ],
)
def test_only_confirmed_membership_resumes_and_other_chats_are_checked(
    storage, outcome
):
    resume, reconcile = storage
    bot = SimpleNamespace(
        id=BOT_ID, get_chat_member=AsyncMock(side_effect=[outcome, MEMBER])
    )
    before_probe = datetime.now(timezone.utc)
    asyncio.run(recovery.recover_paused_chat_memberships(bot))
    assert bot.get_chat_member.await_args_list == [
        call(chat_id=row["chat_id"], user_id=BOT_ID) for row in (FIRST, SECOND)
    ]
    resume_at = resume.call_args.kwargs["resume_at"]
    assert before_probe <= resume_at <= datetime.now(timezone.utc)
    resume.assert_called_once_with(
        SECOND["chat_id"],
        event_at_utc=SECOND["event_at_utc"],
        update_id=SECOND["update_id"],
        resume_at=resume_at,
    )
    reconcile.assert_awaited_once_with(bot, SECOND["chat_id"], now=resume_at)


def test_outdated_snapshot_does_not_reschedule_jobs(storage):
    resume, reconcile = storage
    resume.return_value = False
    bot = SimpleNamespace(id=BOT_ID, get_chat_member=AsyncMock(return_value=MEMBER))
    asyncio.run(recovery.recover_paused_chat_memberships(bot))
    assert resume.call_count == 2
    reconcile.assert_not_awaited()


def test_recovery_honors_repeated_flood_wait_and_rechecks_only_pending_chat(
    storage, monkeypatch
):
    resume, reconcile = storage
    limited = TelegramRetryAfter(
        method=METHOD, message="Too many requests", retry_after=6
    )
    bot = SimpleNamespace(
        id=BOT_ID,
        get_chat_member=AsyncMock(side_effect=[limited, MEMBER, limited, MEMBER]),
    )
    sleep = AsyncMock()
    monkeypatch.setattr(recovery.asyncio, "sleep", sleep)
    asyncio.run(recovery.recover_paused_chat_memberships(bot))
    assert sleep.await_args_list == [call(6), call(60), call(6), call(120)]
    assert bot.get_chat_member.await_args_list == [
        call(chat_id=row["chat_id"], user_id=BOT_ID)
        for row in (FIRST, SECOND, FIRST, FIRST)
    ]
    assert [args.args[0] for args in resume.call_args_list] == [
        SECOND["chat_id"],
        FIRST["chat_id"],
    ]
    assert reconcile.await_count == 2


@pytest.mark.parametrize(
    "transient_error",
    [
        TelegramNetworkError(method=METHOD, message="connection failed"),
        TelegramServerError(method=METHOD, message="server error"),
        ClientDecodeError("Bad response", ValueError(), "body"),
    ],
)
def test_transient_errors_retry_only_unconfirmed_membership(
    storage, monkeypatch, transient_error
):
    resume, _ = storage
    bot = SimpleNamespace(
        id=BOT_ID,
        get_chat_member=AsyncMock(
            side_effect=[transient_error, SimpleNamespace(status="left"), MEMBER]
        ),
    )
    sleep = AsyncMock()
    monkeypatch.setattr(recovery.asyncio, "sleep", sleep)
    asyncio.run(recovery.recover_paused_chat_memberships(bot))
    sleep.assert_awaited_once_with(60)
    assert bot.get_chat_member.await_args_list == [
        call(chat_id=row["chat_id"], user_id=BOT_ID) for row in (FIRST, SECOND, FIRST)
    ]
    assert resume.call_args.args == (FIRST["chat_id"],)


def test_recovery_drops_stale_snapshot_before_another_telegram_request(
    storage, monkeypatch
):
    resume, _ = storage
    monkeypatch.setattr(
        recovery,
        "list_paused_reminder_chats",
        Mock(side_effect=[[FIRST], [{**FIRST, "update_id": 10}]]),
    )
    monkeypatch.setattr(recovery.asyncio, "sleep", AsyncMock())
    bot = SimpleNamespace(
        id=BOT_ID,
        get_chat_member=AsyncMock(
            side_effect=TelegramNetworkError(method=METHOD, message="offline")
        ),
    )
    asyncio.run(recovery.recover_paused_chat_memberships(bot))
    bot.get_chat_member.assert_awaited_once()
    resume.assert_not_called()


@pytest.mark.parametrize("join_offset", [None, 0, 1])
def test_send_denial_respects_newer_membership_updates(monkeypatch, join_offset):
    database.init_db()
    chat_id = FIRST["chat_id"]
    request_at = datetime(2026, 12, 10, 8, 0, 0, 750000, timezone.utc)
    clock = Mock()
    clock.now.return_value = request_at
    monkeypatch.setattr(recovery, "datetime", clock)
    database.apply_chat_membership(
        chat_id, is_member=True, event_at=request_at - timedelta(days=1), update_id=20
    )
    reason = "Forbidden: bot was kicked from the supergroup chat"
    error = TelegramForbiddenError(
        method=SendMessage(chat_id=chat_id, text="Тест"), message=reason
    )

    async def fail_request(bot, method, timeout=None):
        assert isinstance(method, SendMessage)
        if join_offset is not None:
            database.apply_chat_membership(
                chat_id,
                is_member=True,
                event_at=request_at.replace(microsecond=0)
                + timedelta(seconds=join_offset),
                update_id=21,
            )
        clock.now.return_value = request_at + timedelta(seconds=5)
        raise error

    async def send():
        async with Bot(token="123456:synthetic") as bot:
            monkeypatch.setattr(bot.session, "make_request", fail_request)
            bot.session.middleware.register(recovery.pause_on_group_send_denied)
            with pytest.raises(TelegramForbiddenError) as caught:
                await bot.send_message(chat_id=chat_id, text="Тест")
            assert caught.value is error

    asyncio.run(send())
    state = database.get_chat_delivery_membership(chat_id)
    assert bool(state["is_member"]) is (join_offset is not None)
    assert state["update_id"] == (-1 if join_offset is None else 21)


@pytest.mark.parametrize(
    ("method", "reason", "should_pause"),
    [
        (SendMessage(chat_id=-101, text="Тест"), "Forbidden", False),
        (
            SendMessage(chat_id=-101, text="Тест"),
            "Forbidden: bot was kicked from the channel chat",
            False,
        ),
        (
            SendMessage(chat_id=123, text="Тест"),
            "Forbidden: bot was blocked by the user",
            False,
        ),
        (METHOD, "Forbidden: bot is not a member of the group chat", False),
        (
            SendMessage(chat_id=-101, text="Тест"),
            "Forbidden: bot is not a member of the group chat",
            True,
        ),
    ],
)
def test_only_explicit_group_send_denial_records_pause_and_preserves_error(
    monkeypatch, method, reason, should_pause
):
    record = AsyncMock(side_effect=RuntimeError("failed to persist"))
    monkeypatch.setattr(recovery, "update_chat_reminder_membership", record)
    error = TelegramForbiddenError(method=method, message=reason)
    send = AsyncMock(side_effect=error)
    with pytest.raises(TelegramForbiddenError) as caught:
        asyncio.run(recovery.pause_on_group_send_denied(send, object(), method))
    assert caught.value is error
    assert record.await_count == int(should_pause)
