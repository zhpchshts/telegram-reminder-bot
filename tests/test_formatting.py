from datetime import datetime, timezone
import html

import pytest

from app.formatting import (
    format_completed_reminder,
    format_datetime_ru,
    format_period_line,
    format_reminder_read_data_for_list,
    text_reminder_payload,
)
from app.reminder_models import ReminderReadData

TEST_DELIVERY_TRACKING_STARTED_AT = datetime.fromisoformat("2026-07-01T00:00:00+00:00")


@pytest.mark.parametrize(("repeat", "marker"), [(False, "🔔 "), (True, "🔁 ")])
def test_delivery_markers_respect_legacy_message_length(repeat, marker) -> None:
    text = "я" * (4096 - len(marker))
    assert text_reminder_payload(text, repeat=repeat) == {"text": marker + text}
    full = "я" * 4096
    assert text_reminder_payload(full, repeat=repeat) == {"text": full}


def test_completion_date_fits_at_telegram_limit_without_truncating_reminder() -> None:
    completed_at = datetime(2026, 12, 31, 21, 5, tzinfo=timezone.utc)
    suffix = "\n\n✅ Выполнено 1 января в 00:05"
    text = "я" * (4096 - len(suffix))
    assert (
        format_completed_reminder(text, completed_at, "Europe/Moscow") == text + suffix
    )
    assert format_completed_reminder(text + "!", completed_at, "Europe/Moscow") == (
        text + "!\n\n✅ Выполнено"
    )


def test_format_datetime_ru() -> None:
    result = format_datetime_ru(datetime(2026, 6, 8, 12, 12))

    assert result == "08 июня 2026 года в 12:12"


@pytest.mark.parametrize(
    ("timezone_name", "expected"),
    [
        ("UTC", "08 июня 2026 года в 22:00"),
        ("Europe/Moscow", "09 июня 2026 года в 01:00"),
        ("Asia/Yekaterinburg", "09 июня 2026 года в 03:00"),
    ],
)
def test_format_datetime_ru_converts_aware_datetime(timezone_name, expected) -> None:
    assert (
        format_datetime_ru(
            datetime(2026, 6, 8, 22, 0, tzinfo=timezone.utc), timezone_name
        )
        == expected
    )


def test_format_period_line_once() -> None:
    result = format_period_line(schedule_type="once")

    assert result == "один раз"


@pytest.mark.parametrize(
    ("hours", "expected"),
    [
        (1, "каждый час"),
        (2, "раз в 2 часа"),
        (11, "раз в 11 часов"),
        (21, "раз в 21 час"),
    ],
)
def test_format_period_line_every_hours(hours, expected) -> None:
    assert (
        format_period_line(schedule_type="every_hours", interval_hours=hours)
        == expected
    )


def test_format_period_line_every_days() -> None:
    result = format_period_line(
        schedule_type="every_days",
        interval_days=3,
    )

    assert result == "раз в 3 дня"


@pytest.mark.parametrize(
    ("interval", "days", "weeks"),
    [
        (1, "каждый день", "по пятницам"),
        (11, "раз в 11 дней", "раз в 11 недель по пятницам"),
        (21, "раз в 21 день", "раз в 21 неделю по пятницам"),
        (22, "раз в 22 дня", "раз в 22 недели по пятницам"),
    ],
)
def test_interval_word_forms(interval, days, weeks) -> None:
    assert (
        format_period_line(schedule_type="every_days", interval_days=interval) == days
    )
    assert (
        format_period_line(
            schedule_type="every_week", interval_weeks=interval, day_of_week="FRI"
        )
        == weeks
    )


def test_format_period_line_every_week() -> None:
    result = format_period_line(
        schedule_type="every_week",
        interval_weeks=2,
        day_of_week="SUN",
    )

    assert result == "раз в 2 недели по воскресеньям"


def test_format_period_line_monthly_weekday() -> None:
    result = format_period_line(
        schedule_type="monthly_weekday",
        month_week_number=1,
        day_of_week="MON",
    )

    assert result == "в первый понедельник каждого месяца"


@pytest.mark.parametrize(
    ("weekday", "ordinal", "expected"),
    [
        ("WED", 2, "во вторую среду каждого месяца"),
        ("FRI", 3, "в третью пятницу каждого месяца"),
        ("SAT", 4, "в четвёртую субботу каждого месяца"),
        ("SUN", 1, "в первое воскресенье каждого месяца"),
        ("MON", 5, "в пятый понедельник месяца"),
    ],
)
def test_monthly_weekday_agreement(weekday, ordinal, expected) -> None:
    assert (
        format_period_line(
            schedule_type="monthly_weekday",
            month_week_number=ordinal,
            day_of_week=weekday,
        )
        == expected
    )


def test_period_for_dates_not_present_in_every_month_or_year() -> None:
    assert (
        format_period_line(schedule_type="monthly_day", month_day=31)
        == "31-го числа, если оно есть в месяце"
    )
    assert (
        format_period_line(schedule_type="yearly_date", start_at=datetime(2028, 2, 29))
        == "29 февраля в високосные годы"
    )


def test_format_period_line_monthly_day() -> None:
    result = format_period_line(
        schedule_type="monthly_day",
        month_day=11,
    )

    assert result == "11-го числа каждого месяца"


def test_format_period_line_last_month_day() -> None:
    result = format_period_line(
        schedule_type="monthly_day",
        month_day=0,
    )

    assert result == "в последний день каждого месяца"


def test_format_period_line_yearly_date() -> None:
    result = format_period_line(
        schedule_type="yearly_date",
        start_at=datetime(2026, 8, 14, 9, 0),
    )

    assert result == "каждый год 14 августа"


def test_format_reminder_read_data_for_list_every_days() -> None:
    reminder = ReminderReadData(
        id=11,
        chat_id=100,
        reminder_text="Тест every days",
        schedule_type="every_days",
        start_at=datetime(2026, 6, 8, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        interval_days=3,
    )

    result = format_reminder_read_data_for_list(
        reminder,
        "Следующее напоминание: 11 июня 2026 года в 12:12",
    )

    assert result == (
        "<b>Тест every days</b>\n"
        "Следующее напоминание: 11 июня 2026 года в 12:12\n"
        "Повтор: раз в 3 дня\n"
        "Первое напоминание: 08 июня 2026 года в 12:12\n"
        "<code>Asia/Yekaterinburg</code> · Номер <code>11</code>"
    )


def test_format_reminder_read_data_for_list_yearly_date() -> None:
    reminder = ReminderReadData(
        id=12,
        chat_id=100,
        reminder_text="Поздравить с днём рождения",
        schedule_type="yearly_date",
        start_at=datetime(2026, 8, 14, 9, 0),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
    )

    result = format_reminder_read_data_for_list(
        reminder,
        "Следующее напоминание: 14 августа 2026 года в 09:00",
    )

    assert result == (
        "<b>Поздравить с днём рождения</b>\n"
        "Следующее напоминание: 14 августа 2026 года в 09:00\n"
        "Повтор: каждый год 14 августа\n"
        "Первое напоминание: 14 августа 2026 года в 09:00\n"
        "<code>Asia/Yekaterinburg</code> · Номер <code>12</code>"
    )


def test_format_reminder_read_data_for_list_truncates_before_html_escape() -> None:
    reminder_text = "<&>" * 100
    reminder = ReminderReadData(
        id=13,
        chat_id=100,
        reminder_text=reminder_text,
        schedule_type="once",
        start_at=datetime(2026, 8, 14, 9, 0),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
    )

    result = format_reminder_read_data_for_list(
        reminder,
        "Следующее напоминание: 14 августа 2026 года в 09:00",
        text_preview_max_length=10,
    )

    expected_preview = html.escape(reminder_text[:9] + "…")
    assert result.startswith(f"<b>{expected_preview}</b>\n")
    assert html.escape(reminder_text[:10]) not in result


def test_list_distinguishes_completion_repeats_from_the_schedule() -> None:
    reminder = ReminderReadData(
        id=13,
        chat_id=100,
        reminder_text="Заказать воду",
        schedule_type="once",
        start_at=datetime(2026, 6, 8, 12, 12),
        timezone_name="Asia/Yekaterinburg",
        delivery_tracking_started_at_utc=TEST_DELIVERY_TRACKING_STARTED_AT,
        requires_completion=True,
        repeat_interval_minutes=15,
        awaiting_completion=True,
    )
    result = format_reminder_read_data_for_list(
        reminder, "Следующее напоминание не запланировано"
    )
    assert "Ожидает выполнения.\nПовтор: каждые 15 минут до выполнения" in result
    assert "не запланировано" not in result
    assert "один раз" not in result
