import asyncio
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import (
    ClientDecodeError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import EditMessageReplyMarkup
from aiogram.types import Chat, LinkPreviewOptions, Message, MessageEntity
import pytest

from app import tma_buttons
from app.tma_launch import validate_tma_launch_token

DAY = 24 * 60 * 60
NOW = 1_800_000_000
BUTTON = dict(chat_id=-100, message_id=12, chat_type="supergroup", chat_title="Чат")
EDIT = EditMessageReplyMarkup(
    chat_id=BUTTON["chat_id"], message_id=BUTTON["message_id"]
)


@pytest.fixture
def jobs(monkeypatch):
    scheduler = Mock()
    monkeypatch.setattr(tma_buttons, "scheduler", scheduler)
    monkeypatch.setattr(tma_buttons, "time", lambda: NOW)
    return scheduler.add_job


@pytest.fixture
def bot():
    return SimpleNamespace(token="synthetic", edit_message_reply_markup=AsyncMock())


def test_restore_schedules_only_one_date_job_per_button(jobs, monkeypatch, bot):
    monkeypatch.setattr(
        tma_buttons,
        "list_tma_button_refreshes",
        lambda: [
            dict(BUTTON, refresh_at=NOW - 2 * DAY),
            dict(BUTTON, message_id=13, refresh_at=NOW + DAY),
        ],
    )
    tma_buttons.restore_tma_button_refreshes(bot)
    first, second = jobs.call_args_list
    assert first.kwargs["run_date"] == datetime.fromtimestamp(NOW, timezone.utc)
    assert second.kwargs["run_date"] == first.kwargs["run_date"] + timedelta(days=1)
    for job, message_id in [(first, 12), (second, 13)]:
        assert job.kwargs["trigger"] == "date"
        assert job.kwargs["id"] == f"tma-button-refresh:-100:{message_id}"
        assert job.kwargs["replace_existing"] is True
        assert job.kwargs["misfire_grace_time"] is None
    bot.edit_message_reply_markup.assert_not_awaited()


@pytest.mark.parametrize(
    ("outcome", "next_delay"),
    [
        (True, 6 * DAY),
        (False, 60),
        (TelegramBadRequest(method=EDIT, message="message is not modified"), 6 * DAY),
        (TelegramNetworkError(method=EDIT, message="network down"), 60),
        (ClientDecodeError("Malformed response", ValueError(), "raw edit payload"), 60),
        (
            TelegramRetryAfter(method=EDIT, message="flood control", retry_after=128),
            128,
        ),
    ],
)
def test_refresh_edits_same_message_and_persists_next_attempt(
    jobs, monkeypatch, bot, outcome, next_delay, caplog
):
    save = Mock()
    monkeypatch.setattr(tma_buttons, "save_tma_button_refresh", save)
    if isinstance(outcome, Exception):
        bot.edit_message_reply_markup.side_effect = outcome
    else:
        bot.edit_message_reply_markup.return_value = outcome
    tma_buttons.register_tma_button(bot=bot, issued_at=NOW - 6 * DAY, **BUTTON)
    save.assert_called_once_with(**BUTTON, refresh_at=NOW)
    job = jobs.call_args
    asyncio.run(job.args[0](*job.kwargs["args"]))

    bot.edit_message_reply_markup.assert_awaited_once()
    edit = bot.edit_message_reply_markup.await_args.kwargs
    assert (edit["chat_id"], edit["message_id"]) == (-100, 12)
    button = edit["reply_markup"].inline_keyboard[0][0]
    assert button.text == "Открыть Незабудку"
    assert button.style == "primary"
    assert button.url.startswith(tma_buttons.TMA_DIRECT_URL)
    context = validate_tma_launch_token(
        button.url.removeprefix(tma_buttons.TMA_DIRECT_URL), secret=bot.token, now=NOW
    )
    assert context.chat_id == BUTTON["chat_id"]
    save.assert_called_with(**BUTTON, refresh_at=NOW + next_delay)
    assert jobs.call_args.kwargs["run_date"].timestamp() == NOW + next_delay
    assert "raw edit payload" not in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        TelegramBadRequest(method=EDIT, message="message to edit not found"),
        TelegramBadRequest(method=EDIT, message="message can't be edited"),
        TelegramForbiddenError(method=EDIT, message="bot was blocked by the user"),
        TelegramMigrateToChat(
            method=EDIT, message="chat migrated", migrate_to_chat_id=-101
        ),
    ],
)
def test_gone_message_is_removed_without_sending_replacement(
    jobs, monkeypatch, bot, error
):
    delete = Mock()
    monkeypatch.setattr(tma_buttons, "delete_tma_button_refresh", delete)
    monkeypatch.setattr(tma_buttons, "save_tma_button_refresh", Mock())
    bot.edit_message_reply_markup.side_effect = error
    tma_buttons.register_tma_button(bot=bot, issued_at=NOW - 6 * DAY, **BUTTON)
    job = jobs.call_args
    asyncio.run(job.args[0](*job.kwargs["args"]))
    delete.assert_called_once_with(chat_id=-100, message_id=12)
    assert jobs.call_count == 1


def test_failed_database_write_retries_registration_without_reissuing_link(
    jobs, monkeypatch, bot
):
    save = Mock(side_effect=[sqlite3.OperationalError("database is locked"), None])
    monkeypatch.setattr(tma_buttons, "save_tma_button_refresh", save)
    tma_buttons.register_tma_button(bot=bot, issued_at=NOW, **BUTTON)
    retry = jobs.call_args
    assert retry.kwargs["run_date"].timestamp() == NOW + 60
    retry.args[0](*retry.kwargs["args"])
    save.assert_called_with(**BUTTON, refresh_at=NOW + 6 * DAY)
    assert jobs.call_args.kwargs["run_date"].timestamp() == NOW + 6 * DAY
    bot.edit_message_reply_markup.assert_not_awaited()


@pytest.mark.parametrize(
    "notice",
    [
        "Каждая ссылка действует 30 дней. Бот обновляет её в этой кнопке каждые 29 дней.",
        "Каждая ссылка действует 7 дней. Бот обновляет её в этой кнопке каждые 6 дней.",
    ],
)
def test_refresh_preserves_existing_notice_and_next_run(jobs, monkeypatch, bot, notice):
    save = Mock()
    monkeypatch.setattr(tma_buttons, "save_tma_button_refresh", save)
    sent = Message(
        chat=Chat(id=BUTTON["chat_id"], type="supergroup"),
        message_id=BUTTON["message_id"],
        date=datetime.fromtimestamp(NOW, timezone.utc),
        text=f"🌱 /app\n\n{notice}",
        entities=[MessageEntity(type="bot_command", offset=3, length=4)],
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    bot.edit_message_reply_markup.return_value = sent
    bot.edit_message_text = AsyncMock()
    tma_buttons.register_tma_button(bot=bot, issued_at=NOW - 6 * DAY, **BUTTON)
    job = jobs.call_args
    asyncio.run(job.args[0](*job.kwargs["args"]))

    bot.edit_message_reply_markup.assert_awaited_once()
    edit = bot.edit_message_reply_markup.await_args.kwargs
    assert (edit["chat_id"], edit["message_id"]) == (sent.chat.id, sent.message_id)
    assert edit["reply_markup"].inline_keyboard[0][0].style == "primary"
    bot.edit_message_text.assert_not_awaited()
    save.assert_called_with(**BUTTON, refresh_at=NOW + 6 * DAY)
    assert jobs.call_args.kwargs["run_date"].timestamp() == NOW + 6 * DAY


def test_refresh_does_not_add_a_notice_to_new_messages(jobs, monkeypatch, bot):
    monkeypatch.setattr(tma_buttons, "save_tma_button_refresh", Mock())
    bot.edit_message_reply_markup.return_value = Message(
        chat=Chat(id=BUTTON["chat_id"], type="supergroup"),
        message_id=BUTTON["message_id"],
        date=datetime.fromtimestamp(NOW, timezone.utc),
        text="Напоминания этого чата",
    )
    bot.edit_message_text = AsyncMock()
    tma_buttons.register_tma_button(bot=bot, issued_at=NOW, **BUTTON)
    job = jobs.call_args
    asyncio.run(job.args[0](*job.kwargs["args"]))
    bot.edit_message_reply_markup.assert_awaited_once()
    bot.edit_message_text.assert_not_awaited()
