from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from math import ceil
import sqlite3
from time import time

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.config import TMA_DIRECT_URL
from app.database import (
    delete_tma_button_refresh,
    list_tma_button_refreshes,
    save_tma_button_refresh,
)
from app.scheduler import scheduler
from app.tma_launch import create_tma_launch_token

LOGGER = logging.getLogger(__name__)
REFRESH_INTERVAL_SECONDS = 6 * 24 * 60 * 60
RETRY_DELAY_SECONDS = 60
TMA_LAUNCH_LINK_NOTICE = (
    "Каждая ссылка действует 7 дней. Бот обновляет её в этой кнопке каждые 6 дней."
)
_LEGACY_LINK_NOTICE = (
    "Каждая ссылка действует 30 дней. Бот обновляет её в этой кнопке каждые 29 дней."
)


def _can_no_longer_edit(error: Exception) -> bool:
    if isinstance(
        error, (TelegramForbiddenError, TelegramNotFound, TelegramMigrateToChat)
    ):
        return True
    return isinstance(error, TelegramBadRequest) and any(
        reason in error.message.casefold()
        for reason in (
            "message to edit not found",
            "message can't be edited",
            "chat not found",
        )
    )


def build_tma_keyboard(launch_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть Незабудку", url=launch_url)]
        ]
    )


async def _update_legacy_link_notice(
    bot: Bot, message: Message, keyboard: InlineKeyboardMarkup
) -> None:
    if not message.text or not message.text.endswith(f"\n\n{_LEGACY_LINK_NOTICE}"):
        return
    try:
        await bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=message.message_id,
            text=message.text.removesuffix(_LEGACY_LINK_NOTICE)
            + TMA_LAUNCH_LINK_NOTICE,
            entities=message.entities,
            parse_mode=None,
            link_preview_options=message.link_preview_options,
            reply_markup=keyboard,
        )
    except (TelegramAPIError, ClientDecodeError) as error:
        LOGGER.warning(
            "Could not update Mini App button notice: %s", type(error).__name__
        )


def build_tma_launch_url(
    *,
    chat_id: int,
    chat_type: str,
    chat_title: str | None,
    bot_token: str,
    direct_url: str,
    now: int | None = None,
) -> str:
    token = create_tma_launch_token(
        chat_id=chat_id,
        chat_type=chat_type,
        chat_title=chat_title,
        secret=bot_token,
        now=now,
    )
    return f"{direct_url}{token}"


@dataclass(frozen=True)
class _TmaButton:
    chat_id: int
    message_id: int
    chat_type: str
    chat_title: str | None

    def schedule(self, bot: Bot, refresh_at: int) -> None:
        scheduler.add_job(
            self.refresh,
            trigger="date",
            run_date=datetime.fromtimestamp(max(refresh_at, int(time())), timezone.utc),
            args=[bot],
            id=f"tma-button-refresh:{self.chat_id}:{self.message_id}",
            replace_existing=True,
            misfire_grace_time=None,
        )

    def store_next(self, bot: Bot, refresh_at: int | None) -> None:
        try:
            if refresh_at is None:
                delete_tma_button_refresh(
                    chat_id=self.chat_id, message_id=self.message_id
                )
                return
            save_tma_button_refresh(
                chat_id=self.chat_id,
                message_id=self.message_id,
                chat_type=self.chat_type,
                chat_title=self.chat_title,
                refresh_at=refresh_at,
            )
        except sqlite3.Error:
            # Telegram has already answered. Retry the database write itself.
            LOGGER.exception("Could not persist the next Mini App button refresh.")
            scheduler.add_job(
                self.store_next,
                trigger="date",
                run_date=datetime.fromtimestamp(
                    time() + RETRY_DELAY_SECONDS, timezone.utc
                ),
                args=[bot, refresh_at],
                id=f"tma-button-store:{self.chat_id}:{self.message_id}",
                replace_existing=True,
                misfire_grace_time=None,
            )
            return
        self.schedule(bot, refresh_at)

    async def refresh(self, bot: Bot) -> None:
        issued_at = int(time())
        launch_url = build_tma_launch_url(
            chat_id=self.chat_id,
            chat_type=self.chat_type,
            chat_title=self.chat_title,
            bot_token=bot.token,
            direct_url=TMA_DIRECT_URL,
            now=issued_at,
        )
        next_attempt = issued_at + REFRESH_INTERVAL_SECONDS
        keyboard = build_tma_keyboard(launch_url)
        result: Message | bool | None = None
        try:
            result = await bot.edit_message_reply_markup(
                chat_id=self.chat_id,
                message_id=self.message_id,
                reply_markup=keyboard,
            )
            if result is False:
                LOGGER.warning("Telegram did not confirm the Mini App button update.")
                next_attempt = ceil(time()) + RETRY_DELAY_SECONDS
        except (TelegramAPIError, ClientDecodeError) as error:
            if _can_no_longer_edit(error):
                self.store_next(bot, None)
                return
            if not (
                isinstance(error, TelegramBadRequest)
                and "message is not modified" in error.message.casefold()
            ):
                delay = (
                    max(1, error.retry_after)
                    if isinstance(error, TelegramRetryAfter)
                    else RETRY_DELAY_SECONDS
                )
                LOGGER.warning(
                    "Retrying Mini App button update: %s", type(error).__name__
                )
                next_attempt = ceil(time()) + delay
        self.store_next(bot, next_attempt)
        if isinstance(result, Message):
            await _update_legacy_link_notice(bot, result, keyboard)


def register_tma_button(
    *,
    bot: Bot,
    chat_id: int,
    message_id: int,
    chat_type: str,
    chat_title: str | None,
    issued_at: int,
) -> None:
    button = _TmaButton(chat_id, message_id, chat_type, chat_title)
    button.store_next(bot, issued_at + REFRESH_INTERVAL_SECONDS)


def restore_tma_button_refreshes(bot: Bot) -> None:
    if not TMA_DIRECT_URL:
        return
    for row in list_tma_button_refreshes():
        button = _TmaButton(
            row["chat_id"], row["message_id"], row["chat_type"], row["chat_title"]
        )
        button.schedule(bot, row["refresh_at"])
