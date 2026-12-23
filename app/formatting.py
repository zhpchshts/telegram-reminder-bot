import html
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram.utils.formatting import Italic, Text

from app.calendar_trigger import iter_hourly_window_times
from app.constants import (
    COMPLETION_MESSAGE_SUFFIX,
    COMPLETION_REPEAT_INTERVAL_OPTIONS,
    LAST_DAY_OF_MONTH,
    MONTH_NAMES_RU,
    ORDINAL_NAMES_RU,
    TELEGRAM_MESSAGE_MAX_LENGTH,
    WEEKDAY_NAMES_RU_PLURAL,
    WEEKDAY_NAMES_RU_SINGLE,
)
from app.reminder_models import ReminderReadData, hourly_fields, schedule_start_at

LATE_REMINDER_NOTICE_THRESHOLD = timedelta(minutes=5)


def format_completed_reminder(
    text: str, completed_at_utc: datetime, timezone_name: str
) -> str:
    local = completed_at_utc.astimezone(ZoneInfo(timezone_name))
    marked = f"{text}{COMPLETION_MESSAGE_SUFFIX}"
    dated = f"{marked} {local.day} {MONTH_NAMES_RU[local.month]} в {local:%H:%M}"
    # Some legacy reminders only have room for the original short mark.
    return dated if len(dated) <= TELEGRAM_MESSAGE_MAX_LENGTH else marked


def format_late_reminder_notice(
    scheduled_for_utc: datetime, timezone_name: str, now: datetime
) -> str:
    if now - scheduled_for_utc < LATE_REMINDER_NOTICE_THRESHOLD:
        return ""
    local = scheduled_for_utc.astimezone(ZoneInfo(timezone_name))
    return (
        "⚠️ Доставлено с опозданием\n"
        f"По плану — {local:%H:%M} · {local.day} {MONTH_NAMES_RU[local.month]} {local.year}"
    )


def text_reminder_payload(
    text: str, *, repeat: bool = False, late_notice: str = ""
) -> dict[str, Any]:
    marker = "🔁 " if repeat else "🔔 "
    # Keep legacy reminders intact even if they leave no room for decoration.
    if len(marker) + len(text) <= TELEGRAM_MESSAGE_MAX_LENGTH:
        text = marker + text
    if late_notice and len(text) + 2 + len(late_notice) <= TELEGRAM_MESSAGE_MAX_LENGTH:
        return Text(text, "\n\n", Italic(late_notice)).as_kwargs()
    return {"text": text}


def format_datetime_ru(
    value: datetime,
    timezone_name: str | None = None,
) -> str:
    display_value = value
    if timezone_name and value.tzinfo is not None:
        display_value = value.astimezone(ZoneInfo(timezone_name))

    display_value = display_value.replace(tzinfo=None)
    month_name = MONTH_NAMES_RU[display_value.month]
    return f"{display_value.day:02d} {month_name} {display_value.year} года в {display_value:%H:%M}"


def _interval_unit(count: int, singular: str, few: str, many: str) -> str:
    if 11 <= count % 100 <= 14:
        return many
    if count % 10 == 1:
        return singular
    if 2 <= count % 10 <= 4:
        return few
    return many


def format_period_line(
    *,
    schedule_type: str,
    interval_hours: int | None = None,
    window_start: str | None = None,
    window_end: str | None = None,
    interval_days: int | None = None,
    interval_weeks: int | None = None,
    day_of_week: str | None = None,
    month_week_number: int | None = None,
    month_day: int | None = None,
    start_at: datetime | None = None,
) -> str:
    if schedule_type == "once":
        return "один раз"

    if schedule_type == "every_hours" and interval_hours is not None:
        unit = _interval_unit(interval_hours, "час", "часа", "часов")
        period = (
            "каждый час" if interval_hours == 1 else f"раз в {interval_hours} {unit}"
        )
        if window_start is not None:
            slots = iter_hourly_window_times(interval_hours, window_start, window_end)
            if len(tuple(slots)) == 1:
                return f"ежедневно в {window_start}"
            return f"{period} с {window_start} до {window_end}"
        return period

    if schedule_type == "every_days" and interval_days is not None:
        if interval_days == 1:
            return "каждый день"
        unit = _interval_unit(interval_days, "день", "дня", "дней")
        return f"раз в {interval_days} {unit}"

    if schedule_type == "every_week" and interval_weeks is not None:
        weekday_name = WEEKDAY_NAMES_RU_PLURAL.get(str(day_of_week), str(day_of_week))
        if interval_weeks == 1:
            return f"по {weekday_name}"
        unit = _interval_unit(interval_weeks, "неделю", "недели", "недель")
        return f"раз в {interval_weeks} {unit} по {weekday_name}"

    if schedule_type == "monthly_weekday":
        masculine, feminine, neuter = ORDINAL_NAMES_RU.get(
            month_week_number, (str(month_week_number),) * 3
        )
        ordinal_name = masculine
        if day_of_week in {"WED", "FRI", "SAT"}:
            ordinal_name = feminine
        elif day_of_week == "SUN":
            ordinal_name = neuter
        weekday_name = WEEKDAY_NAMES_RU_SINGLE.get(str(day_of_week), str(day_of_week))
        month = "месяца" if month_week_number == 5 else "каждого месяца"
        return f"{ordinal_name} {weekday_name} {month}"

    if schedule_type == "monthly_day":
        if month_day == LAST_DAY_OF_MONTH:
            return "в последний день каждого месяца"

        if month_day in {29, 30, 31}:
            return f"{month_day}-го числа, если оно есть в месяце"
        return f"{month_day}-го числа каждого месяца"

    if schedule_type == "yearly_date":
        if start_at is None:
            return "каждый год"

        if start_at.month == 2 and start_at.day == 29:
            return "29 февраля в високосные годы"

        month_name = MONTH_NAMES_RU[start_at.month]
        return f"каждый год {start_at.day} {month_name}"

    return schedule_type


def format_reminder_read_data_for_list(
    reminder: ReminderReadData,
    next_run_line: str,
    *,
    text_preview_max_length: int | None = None,
) -> str:
    reminder_text = reminder.reminder_text
    if (
        text_preview_max_length is not None
        and len(reminder_text) > text_preview_max_length
    ):
        reminder_text = reminder_text[: text_preview_max_length - 1] + "…"

    reminder_text = html.escape(reminder_text)
    period = html.escape(
        format_period_line(
            schedule_type=reminder.schedule_type,
            **hourly_fields(reminder),
            interval_days=reminder.interval_days,
            interval_weeks=reminder.interval_weeks,
            day_of_week=reminder.day_of_week,
            month_week_number=reminder.month_week_number,
            month_day=reminder.month_day,
            start_at=reminder.start_at
            if reminder.schedule_type == "yearly_date"
            else None,
        )
    )
    first_run = html.escape(
        format_datetime_ru(schedule_start_at(reminder), reminder.timezone_name)
    )
    next_run = html.escape(next_run_line)
    if reminder.schedule_type == "once" and reminder.awaiting_completion:
        next_run = "Ожидает выполнения."
    if reminder.requires_completion and reminder.repeat_interval_minutes:
        minutes = reminder.repeat_interval_minutes
        label = dict(COMPLETION_REPEAT_INTERVAL_OPTIONS).get(minutes, f"{minutes} мин.")
        repeat = "каждый час" if minutes == 60 else f"каждые {label}"
        if reminder.schedule_type == "once":
            period = f"{repeat} до выполнения"
        else:
            period += f"\nДо выполнения — {repeat}"
    timezone_name = html.escape(reminder.timezone_name)

    start_label = (
        "Начало расписания"
        if reminder.schedule_type == "every_hours"
        else "Первое напоминание"
    )
    return (
        f"<b>{reminder_text}</b>\n"
        f"{next_run}\n"
        f"Повтор: {period}\n"
        f"{start_label}: {first_run}\n"
        f"<code>{timezone_name}</code> · Номер <code>{reminder.id}</code>"
    )
