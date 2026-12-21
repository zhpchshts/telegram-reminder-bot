from collections.abc import Callable
from datetime import datetime
from time import time
from zoneinfo import ZoneInfo

from aiogram import Bot, Router
from aiogram.filters import IS_MEMBER, Command
from aiogram.types import (
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)

from app.constants import REMINDER_TEXT_MAX_LENGTH, TIMEZONE_LOOKUP_URL, WEEKDAY_HELP
from app.config import TMA_DIRECT_URL
from app.formatting import format_datetime_ru
from app.reminder_models import ReminderCreateData
from app.reminder_parsing import (
    ReminderParseError,
    ReminderParseResult,
    parse_delete_command,
    parse_every_days_command,
    parse_every_days_from_command,
    parse_every_week_command,
    parse_every_week_from_command,
    parse_monthly_day_command,
    parse_monthly_day_from_command,
    parse_monthly_weekday_command,
    parse_monthly_weekday_from_command,
    parse_remind_command,
    parse_timezone_command,
)
from app.reminder_service import (
    ActiveReminderLimitError,
    ReminderSchedulingError,
    ReminderTextTooLongError,
    build_active_reminders_list_messages_for_chat,
    build_created_reminder_messages,
    create_scheduled_reminder,
    delete_active_reminder_for_chat,
    get_chat_timezone_name,
    set_chat_timezone_for_chat,
)
from app.scheduler import update_chat_reminder_membership
from app.tma_buttons import (
    build_tma_keyboard,
    build_tma_launch_url,
    register_tma_button,
)

router = Router()
NO_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)
COMMAND_HINTS = "/help — справка\n/examples — примеры команд"
TMA_LINK_WARNING = (
    "Не пересылай это сообщение. По ссылке можно управлять напоминаниями этого чата."
)
ParseCommand = Callable[[str | None, str], ReminderParseResult]


@router.my_chat_member()
async def bot_membership_changed(
    event: ChatMemberUpdated, bot: Bot, event_update: Update
) -> None:
    is_member = IS_MEMBER.check(member=event.new_chat_member)
    if IS_MEMBER.check(member=event.old_chat_member) != is_member:
        await update_chat_reminder_membership(
            bot,
            event.chat.id,
            is_member=is_member,
            event_at=event.date,
            update_id=event_update.update_id,
        )


def is_plain_reply_message(message: Message) -> bool:
    if not message.text or message.text.startswith("/"):
        return False

    return message.reply_to_message is not None


def build_tma_keyboard_for_message(
    message: Message, *, issued_at: int | None = None
) -> InlineKeyboardMarkup | None:
    try:
        bot_token = message.bot.token
    except (AttributeError, RuntimeError):
        bot_token = None

    if not TMA_DIRECT_URL or not bot_token:
        return None

    launch_url = build_tma_launch_url(
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        chat_title=message.chat.title,
        bot_token=bot_token,
        direct_url=TMA_DIRECT_URL,
        now=issued_at,
    )
    return build_tma_keyboard(launch_url)


async def answer_with_tma_button(
    message: Message,
    text: str,
    *,
    button_hint: str = "",
    unavailable_text: str | None = None,
    **answer_options: LinkPreviewOptions,
) -> None:
    issued_at = int(time())
    keyboard = build_tma_keyboard_for_message(message, issued_at=issued_at)
    if keyboard is None and unavailable_text is not None:
        await message.answer(unavailable_text, **answer_options)
        return

    if keyboard is not None:
        text = f"{text}{button_hint}\n\n{TMA_LINK_WARNING}"

    sent = await message.answer(
        text, parse_mode="HTML", reply_markup=keyboard, **answer_options
    )
    if keyboard is not None and sent.message_id:
        register_tma_button(
            bot=message.bot,
            chat_id=sent.chat.id,
            message_id=sent.message_id,
            chat_type=sent.chat.type,
            chat_title=sent.chat.title,
            issued_at=issued_at,
        )


async def reject_past_datetime(
    message: Message,
    *,
    start_at: datetime,
    heading: str,
    timezone_name: str,
    show_candidate: bool = False,
) -> bool:
    timezone = ZoneInfo(timezone_name)
    now = datetime.now(timezone)

    if start_at > now:
        return False

    lines = [heading, ""]

    if show_candidate:
        lines.append(
            f"Первое напоминание по расписанию — {format_datetime_ru(start_at, timezone_name)}."
        )

    lines.append(
        f"Сейчас ({timezone_name}) — {format_datetime_ru(now, timezone_name)}."
    )

    await message.answer("\n".join(lines))
    return True


async def create_schedule_and_confirm(
    message: Message,
    bot: Bot,
    *,
    data: ReminderCreateData,
) -> None:
    try:
        reminder_id = create_scheduled_reminder(
            bot=bot,
            chat_id=message.chat.id,
            data=data,
        )
    except ActiveReminderLimitError as error:
        await message.answer(str(error))
        return
    except ReminderTextTooLongError:
        await message.answer(
            f"Сократи текст напоминания до {REMINDER_TEXT_MAX_LENGTH} символов."
        )
        return
    except ReminderSchedulingError:
        await message.answer(
            "Не удалось запланировать напоминание. Попробуй ещё раз чуть позже."
        )
        return
    except ValueError:
        await message.answer(
            "Не удалось создать напоминание. Проверь текст, дату, время и повтор."
        )
        return
    answer_messages = build_created_reminder_messages(
        reminder_id=reminder_id,
        data=data,
    )

    for answer_text in answer_messages:
        await message.answer(answer_text)


async def answer_parse_error(
    message: Message,
    *,
    error: ReminderParseError,
    usage_text: str,
    invalid_datetime_text: str | None = None,
) -> None:
    error_text = str(error)

    if error_text == "Не хватает данных.":
        await message.answer(f"{error_text}\n\n{usage_text}")
        return

    if error_text == "Не понял день недели.":
        await message.answer(
            f"Укажи день недели тремя латинскими буквами.\n\n{WEEKDAY_HELP}"
        )
        return

    if invalid_datetime_text and error_text.startswith(
        ("Не смог разобрать дату", "Не смог разобрать время")
    ):
        await message.answer(invalid_datetime_text)
        return

    await message.answer(error_text)


async def parse_create_command_or_answer(
    message: Message,
    *,
    parser: ParseCommand,
    usage_text: str,
    invalid_datetime_text: str | None = None,
) -> ReminderParseResult | None:
    timezone_name = get_chat_timezone_name(message.chat.id)

    try:
        return parser(message.text, timezone_name)
    except ReminderParseError as error:
        await answer_parse_error(
            message,
            error=error,
            usage_text=usage_text,
            invalid_datetime_text=invalid_datetime_text,
        )
        return None


async def handle_create_command(
    message: Message,
    bot: Bot,
    *,
    parser: ParseCommand,
    usage_text: str,
    invalid_datetime_text: str | None = None,
) -> None:
    parse_result = await parse_create_command_or_answer(
        message,
        parser=parser,
        usage_text=usage_text,
        invalid_datetime_text=invalid_datetime_text,
    )

    if parse_result is None:
        return

    if parse_result.reject_past_heading and await reject_past_datetime(
        message,
        start_at=parse_result.data.start_at,
        heading=parse_result.reject_past_heading,
        timezone_name=parse_result.data.timezone_name,
        show_candidate=parse_result.reject_past_show_candidate,
    ):
        return

    await create_schedule_and_confirm(
        message,
        bot,
        data=parse_result.data,
    )


@router.message(Command("start"))
async def start(message: Message) -> None:
    text = (
        "<b>Привет! Я Незабудка.</b>\n\n"
        "Помогу вовремя вспомнить о важных делах.\n\n"
        "Создавай разовые и повторяющиеся напоминания, "
        "следи за выполнением и получай прогноз погоды.\n\n"
        f"{COMMAND_HINTS}"
    )
    await answer_with_tma_button(
        message, text, button_hint="\n\nНажми кнопку ниже, чтобы начать."
    )


@router.message(Command("app"))
async def app_command(message: Message) -> None:
    await answer_with_tma_button(
        message,
        "<b>Напоминания этого чата</b>",
        unavailable_text=(
            "Сейчас не удаётся открыть Незабудку.\n\n"
            "/list — активные напоминания\n/examples — примеры команд"
        ),
    )


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    text = (
        "<b>Напоминания этого чата</b>\n"
        "/app — открыть Незабудку\n"
        "/list — показать активные напоминания\n"
        "/delete НОМЕР — сразу удалить напоминание для всего чата\n"
        "/examples — примеры команд\n\n"
        "<b>Создать напоминание командой</b>\n"
        "/remind — один раз\n"
        "/every_days — например, раз в 3 дня\n"
        "/every_week — например, раз в 2 недели по воскресеньям\n"
        "/monthly_weekday — например, в первый понедельник месяца\n"
        "/monthly_day — в определённое число месяца\n"
        f"Дни недели\n{WEEKDAY_HELP}\n\n"
        "<b>Часовой пояс чата</b>\n"
        "/timezone — узнать текущий пояс\n"
        "Чтобы изменить его, укажи название, например "
        "<code>/timezone Asia/Yekaterinburg</code>.\n"
        "Уже созданные напоминания сохранят свой часовой пояс.\n"
        f'<a href="{TIMEZONE_LOOKUP_URL}">Узнать свой часовой пояс</a>'
    )
    await answer_with_tma_button(message, text, link_preview_options=NO_LINK_PREVIEW)


@router.message(Command("examples"))
async def examples_command(message: Message) -> None:
    await message.answer(
        "Примеры команд\n"
        "Вместо даты в примере укажи нужную дату в будущем.\n\n"
        "Один раз\n"
        "/remind 2030-06-10 12:12 Позвонить врачу\n\n"
        "Каждый день\n"
        "/every_days 1 12:12 Выпить воду\n\n"
        "Раз в 3 дня\n"
        "/every_days 3 12:12 Полить цветы\n\n"
        "Каждую субботу\n"
        "/every_week 1 SAT 12:12 Запланировать покупки\n\n"
        "Раз в 2 недели по воскресеньям\n"
        "/every_week 2 SUN 12:12 Проверить отчёт\n\n"
        "В первый понедельник месяца\n"
        "/monthly_weekday 1 MON 12:12 Оплатить сервисы\n\n"
        "Раз в 3 дня с выбранной даты\n"
        "/every_days_from 3 2030-06-10 12:12 Полить цветы\n\n"
        "11-го числа каждого месяца\n"
        "/monthly_day 11 12:12 Оплатить интернет\n\n"
        "11-го числа каждого месяца с выбранной даты\n"
        "/monthly_day_from 11 2030-07-01 12:12 Оплатить интернет\n\n"
        "Изменить часовой пояс чата\n"
        "/timezone Asia/Yekaterinburg"
    )


@router.message(Command("timezone"))
async def timezone_command(message: Message) -> None:
    try:
        timezone_name = parse_timezone_command(message.text)
    except ReminderParseError as error:
        await message.answer(str(error))
        return

    if timezone_name is None:
        current_timezone = get_chat_timezone_name(message.chat.id)

        await message.answer(
            f"Часовой пояс чата — {current_timezone}.\n\n"
            "Пример смены часового пояса\n"
            "/timezone Asia/Yekaterinburg\n\n"
            "Найти свой часовой пояс\n"
            f"{TIMEZONE_LOOKUP_URL}",
            link_preview_options=NO_LINK_PREVIEW,
        )
        return

    is_timezone_updated = set_chat_timezone_for_chat(
        chat_id=message.chat.id,
        timezone_name=timezone_name,
    )

    if not is_timezone_updated:
        await message.answer(
            "Не удалось распознать часовой пояс. Проверь название.\n\n"
            "Примеры\n"
            "/timezone Asia/Yekaterinburg\n"
            "/timezone Europe/Moscow\n"
            "/timezone Asia/Almaty\n\n"
            "Найти свой часовой пояс\n"
            f"{TIMEZONE_LOOKUP_URL}",
            link_preview_options=NO_LINK_PREVIEW,
        )
        return

    await message.answer(
        f"Часовой пояс чата изменён на {timezone_name}.\n"
        "Изменение действует только для новых напоминаний."
    )


@router.message(Command("remind"))
async def remind(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_remind_command,
        usage_text="/remind ГГГГ-ММ-ДД ЧЧ:ММ Текст",
        invalid_datetime_text="Укажи дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.",
    )


@router.message(Command("every_days"))
async def every_days(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_every_days_command,
        usage_text=(
            "/every_days ДНИ ЧЧ:ММ Текст\n\n"
            "Раз в 3 дня\n"
            "/every_days 3 12:12 Полить цветы"
        ),
        invalid_datetime_text="Укажи время в формате ЧЧ:ММ, например 12:30.",
    )


@router.message(Command("every_days_from"))
async def every_days_from(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_every_days_from_command,
        usage_text="/every_days_from ДНИ ГГГГ-ММ-ДД ЧЧ:ММ Текст",
        invalid_datetime_text="Укажи дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.",
    )


@router.message(Command("every_week"))
async def every_week(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_every_week_command,
        usage_text=(
            "/every_week НЕДЕЛИ ДЕНЬ ЧЧ:ММ Текст\n\n"
            "Раз в 2 недели по воскресеньям\n"
            "/every_week 2 SUN 12:12 Проверить отчёт"
        ),
        invalid_datetime_text="Укажи время в формате ЧЧ:ММ, например 12:30.",
    )


@router.message(Command("every_week_from"))
async def every_week_from(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_every_week_from_command,
        usage_text=(
            "/every_week_from НЕДЕЛИ ДЕНЬ ГГГГ-ММ-ДД ЧЧ:ММ Текст\n\n"
            "Раз в 2 недели по воскресеньям с выбранной даты\n"
            "/every_week_from 2 SUN 2030-06-16 12:12 Проверить отчёт"
        ),
        invalid_datetime_text="Укажи дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.",
    )


@router.message(Command("monthly_weekday"))
async def monthly_weekday(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_monthly_weekday_command,
        usage_text=(
            "/monthly_weekday НОМЕР ДЕНЬ ЧЧ:ММ Текст\n\n"
            "В первый понедельник месяца\n"
            "/monthly_weekday 1 MON 12:12 Оплатить сервисы"
        ),
        invalid_datetime_text="Укажи время в формате ЧЧ:ММ, например 12:30.",
    )


@router.message(Command("monthly_weekday_from"))
async def monthly_weekday_from(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_monthly_weekday_from_command,
        usage_text=(
            "/monthly_weekday_from НОМЕР ДЕНЬ ГГГГ-ММ-ДД ЧЧ:ММ Текст\n\n"
            "В первый понедельник месяца с выбранной даты\n"
            "/monthly_weekday_from 1 MON 2030-07-01 12:12 Оплатить сервисы"
        ),
        invalid_datetime_text="Укажи дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.",
    )


@router.message(Command("monthly_day"))
async def monthly_day(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_monthly_day_command,
        usage_text=(
            "/monthly_day ЧИСЛО ЧЧ:ММ Текст\n\n"
            "11-го числа каждого месяца\n"
            "/monthly_day 11 12:12 Оплатить интернет"
        ),
        invalid_datetime_text="Укажи время в формате ЧЧ:ММ, например 12:30.",
    )


@router.message(Command("monthly_day_from"))
async def monthly_day_from(message: Message, bot: Bot) -> None:
    await handle_create_command(
        message,
        bot,
        parser=parse_monthly_day_from_command,
        usage_text=(
            "/monthly_day_from ЧИСЛО ГГГГ-ММ-ДД ЧЧ:ММ Текст\n\n"
            "11-го числа каждого месяца с выбранной даты\n"
            "/monthly_day_from 11 2030-07-01 12:12 Оплатить интернет"
        ),
        invalid_datetime_text="Укажи дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.",
    )


@router.message(Command("list"))
async def list_reminders(message: Message) -> None:
    answer_messages = build_active_reminders_list_messages_for_chat(message.chat.id)

    if answer_messages is None:
        await message.answer("В этом чате нет активных напоминаний.")
        return

    for answer_text in answer_messages:
        await message.answer(answer_text, parse_mode="HTML")


@router.message(Command("delete"))
async def delete_reminder(message: Message) -> None:
    usage_text = (
        "Найди номер напоминания с помощью /list и отправь /delete с этим номером.\n"
        "Напоминание удалится сразу для всего чата."
    )

    try:
        reminder_id = parse_delete_command(message.text)
    except ReminderParseError as error:
        if str(error) == "Не хватает данных.":
            await message.answer(usage_text)
            return

        if str(error) == "ID должен быть числом.":
            await message.answer(f"Укажи номер цифрами.\n\n{usage_text}")
            return

        await message.answer(str(error))
        return

    was_deleted = delete_active_reminder_for_chat(
        reminder_id=reminder_id,
        chat_id=message.chat.id,
    )

    if not was_deleted:
        await message.answer(
            f"В этом чате нет активного напоминания №{reminder_id}. Проверь номер в /list."
        )
        return

    await message.answer(f"Напоминание №{reminder_id} удалено.")


@router.message()
async def unknown_message(message: Message) -> None:
    if not message.text:
        return

    if is_plain_reply_message(message):
        return

    if message.text.startswith("/"):
        heading = "Не знаю такую команду."
    else:
        heading = "Хочешь создать напоминание? Открой Незабудку и укажи, о чём и когда напомнить."

    await answer_with_tma_button(message, f"{heading}\n\n{COMMAND_HINTS}")
