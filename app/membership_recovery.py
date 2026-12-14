import asyncio
from datetime import datetime, timezone
import logging

from aiogram import Bot
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import IS_MEMBER
from aiogram.methods import SendMessage, TelegramMethod
from aiogram.methods.base import Response, TelegramType

from app.database import list_paused_reminder_chats, resume_chat_if_still_paused
from app.scheduler import reconcile_chat_reminder_jobs, update_chat_reminder_membership

LOGGER = logging.getLogger(__name__)
GROUP_ABSENCE_ERRORS = {
    "Forbidden: bot was kicked from the group chat",
    "Forbidden: bot was kicked from the supergroup chat",
    "Forbidden: bot is not a member of the group chat",
    "Forbidden: bot is not a member of the supergroup chat",
}


async def pause_on_group_send_denied(
    make_request: NextRequestMiddlewareType[TelegramType],
    bot: Bot,
    method: TelegramMethod[TelegramType],
) -> Response[TelegramType]:
    if (
        not isinstance(method, SendMessage)
        or not isinstance(method.chat_id, int)
        or method.chat_id >= 0
    ):
        return await make_request(bot, method)

    started_at = datetime.now(timezone.utc)
    try:
        return await make_request(bot, method)
    except TelegramForbiddenError as error:
        if error.message in GROUP_ABSENCE_ERRORS:
            try:
                # A real membership update in the same second takes precedence.
                await update_chat_reminder_membership(
                    bot,
                    method.chat_id,
                    is_member=False,
                    event_at=started_at,
                    update_id=-1,
                )
            except Exception as persist_error:
                LOGGER.warning(
                    "Could not record group removal: %s", type(persist_error).__name__
                )
        raise


async def recover_paused_chat_memberships(bot: Bot) -> None:
    """Check saved pauses at startup, retrying only inconclusive transient failures."""
    rows = await asyncio.to_thread(list_paused_reminder_chats)
    retry_delay = 60
    while rows:
        retries = {}
        for row in rows:
            chat_id = row["chat_id"]
            try:
                member = await bot.get_chat_member(chat_id=chat_id, user_id=bot.id)
                if not IS_MEMBER.check(member=member):
                    continue
                now = datetime.now(timezone.utc)
                resumed = await asyncio.to_thread(
                    resume_chat_if_still_paused,
                    chat_id,
                    event_at_utc=row["event_at_utc"],
                    update_id=row["update_id"],
                    resume_at=now,
                )
                if resumed:
                    await reconcile_chat_reminder_jobs(bot, chat_id, now=now)
            except (
                ClientDecodeError,
                TelegramNetworkError,
                TelegramServerError,
                TelegramRetryAfter,
            ) as error:
                retries[chat_id] = (row["event_at_utc"], row["update_id"])
                if isinstance(error, TelegramRetryAfter):
                    await asyncio.sleep(max(1, error.retry_after))
            except Exception as error:
                LOGGER.warning(
                    "Could not recover paused chat membership: %s", type(error).__name__
                )
        if not retries:
            return
        await asyncio.sleep(retry_delay)
        retry_delay = min(retry_delay * 2, 3600)
        rows = [
            row
            for row in await asyncio.to_thread(list_paused_reminder_chats)
            if retries.get(row["chat_id"]) == (row["event_at_utc"], row["update_id"])
        ]
