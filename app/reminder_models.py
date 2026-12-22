from dataclasses import dataclass
from datetime import datetime

from app.constants import REMINDER_KIND_TEXT


@dataclass(frozen=True, slots=True)
class ReminderCreateData:
    reminder_text: str
    schedule_type: str
    start_at: datetime
    timezone_name: str
    reminder_kind: str = REMINDER_KIND_TEXT
    delete_after_two_days: bool = False
    requires_completion: bool = False
    repeat_interval_minutes: int | None = None
    interval_days: int | None = None
    interval_weeks: int | None = None
    day_of_week: str | None = None
    month_week_number: int | None = None
    month_day: int | None = None
    interval_hours: int | None = None
    window_start: str | None = None
    window_end: str | None = None


@dataclass(frozen=True, slots=True)
class ReminderReadData:
    id: int
    chat_id: int
    reminder_text: str
    schedule_type: str
    start_at: datetime
    timezone_name: str
    delivery_tracking_started_at_utc: datetime
    last_handled_scheduled_for_utc: datetime | None = None
    reminder_kind: str = REMINDER_KIND_TEXT
    delete_after_two_days: bool = False
    requires_completion: bool = False
    repeat_interval_minutes: int | None = None
    awaiting_completion: bool = False
    revision: int = 1
    interval_days: int | None = None
    interval_weeks: int | None = None
    day_of_week: str | None = None
    month_week_number: int | None = None
    month_day: int | None = None
    delivery_paused: bool = False
    delivery_resumed_at_utc: datetime | None = None
    last_sent_at_utc: datetime | None = None
    interval_hours: int | None = None
    window_start: str | None = None
    window_end: str | None = None


def hourly_fields(
    data: ReminderCreateData | ReminderReadData,
) -> dict[str, int | str | None]:
    """Keep the existing request and response shape for other schedules."""
    if data.schedule_type != "every_hours":
        return {}
    return {
        "interval_hours": data.interval_hours,
        "window_start": data.window_start,
        "window_end": data.window_end,
    }
