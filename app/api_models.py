from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationInfo,
    field_validator,
)
from pydantic_core import PydanticKnownError

from app.calendar_trigger import iter_hourly_window_times
from app.constants import (
    COMPLETION_REMINDER_TEXT_MAX_LENGTH,
    COMPLETION_REPEAT_INTERVAL_OPTIONS,
    LAST_DAY_OF_MONTH,
    MAX_INTERVAL_DAYS,
    MAX_INTERVAL_HOURS,
    MAX_INTERVAL_WEEKS,
    MAX_WEATHER_LOCATIONS,
    REMINDER_KIND_TEXT,
    REMINDER_KIND_WEATHER,
    REMINDER_TEXT_MAX_LENGTH,
    SQLITE_INT64_MAX,
    WEATHER_LOCATION_MAX_LENGTH,
    WEATHER_REMINDER_TEXT_MAX_LENGTH,
)
from app.formatting import format_period_line
from app.reminder_models import (
    ReminderCreateData,
    ReminderReadData,
    hourly_fields,
    schedule_start_at,
)
from app.schedule_calculations import (
    get_schedule_start_at_on_or_after,
    resolve_local_datetime,
)

HOURLY_MINUTE_ERROR = "Hourly start_at must use whole minutes."


class ReminderResponse(BaseModel):
    id: int
    chat_id: int
    reminder_text: str
    reminder_kind: str = REMINDER_KIND_TEXT
    delete_after_two_days: bool = False
    requires_completion: bool = False
    repeat_interval_minutes: int | None = None
    awaiting_completion: bool = False
    last_sent_at: AwareDatetime | None = None
    schedule_type: str
    start_at: datetime
    next_run_at: datetime | None = None
    next_run_notice: str | None = None
    timezone_name: str
    is_repeating: bool
    period: str
    interval_hours: int | None = None
    window_end: str | None = None
    interval_days: int | None = None
    interval_weeks: int | None = None
    day_of_week: str | None = None
    month_week_number: int | None = None
    month_day: int | None = None
    revision: int = 1


class StrictRequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReminderCreateRequest(StrictRequestModel):
    reminder_kind: Literal["text", "weather"] = REMINDER_KIND_TEXT
    reminder_text: str = Field(
        min_length=1,
        max_length=max(REMINDER_TEXT_MAX_LENGTH, WEATHER_REMINDER_TEXT_MAX_LENGTH),
    )
    delete_after_two_days: StrictBool = False
    requires_completion: StrictBool = False
    repeat_interval_minutes: int | None = Field(default=None, strict=True, ge=1)
    schedule_type: Literal[
        "once",
        "yearly_date",
        "every_hours",
        "every_days",
        "every_week",
        "monthly_weekday",
        "monthly_day",
    ]
    start_at: datetime
    timezone_name: str = Field(min_length=1, max_length=128)
    interval_hours: int | None = Field(
        default=None, strict=True, ge=1, le=MAX_INTERVAL_HOURS
    )
    window_end: str | None = None
    interval_days: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        le=MAX_INTERVAL_DAYS,
    )
    interval_weeks: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        le=MAX_INTERVAL_WEEKS,
    )
    day_of_week: Literal["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"] | None = None
    month_week_number: int | None = Field(default=None, strict=True, ge=1, le=5)
    month_day: int | None = Field(default=None, strict=True, ge=0, le=31)

    @field_validator("start_at")
    @classmethod
    def validate_hourly_minutes(cls, value: datetime, info: ValidationInfo) -> datetime:
        # Preview and update can echo seconds from an older reminder. The API
        # checks these against the stored schedule before accepting the edit.
        if info.data.get("schedule_type") == "every_hours" and (
            value.microsecond or (value.second and cls is ReminderCreateRequest)
        ):
            raise ValueError(HOURLY_MINUTE_ERROR)
        return value

    @field_validator("reminder_text", mode="before")
    @classmethod
    def validate_text_length(cls, value: object, info: ValidationInfo) -> object:
        limit = (
            WEATHER_REMINDER_TEXT_MAX_LENGTH
            if info.data.get("reminder_kind") == REMINDER_KIND_WEATHER
            else REMINDER_TEXT_MAX_LENGTH
        )
        if isinstance(value, str) and len(value) > limit:
            raise PydanticKnownError("string_too_long", {"max_length": limit})
        return value


class ReminderUpdateRequest(ReminderCreateRequest):
    expected_revision: int = Field(strict=True, ge=1, le=SQLITE_INT64_MAX)


class ReminderPreviewRequest(ReminderCreateRequest):
    reminder_id: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        le=SQLITE_INT64_MAX,
    )
    expected_revision: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        le=SQLITE_INT64_MAX,
    )


class ReminderPreviewResponse(BaseModel):
    reminder_text: str
    reminder_kind: str = REMINDER_KIND_TEXT
    delete_after_two_days: bool = False
    requires_completion: bool = False
    repeat_interval_minutes: int | None = None
    schedule_type: str
    start_at: datetime
    timezone_name: str
    is_repeating: bool
    period: str | None = None
    next_run_at: datetime | None = None
    next_run_notice: str | None = None


class ChatTimezoneResponse(BaseModel):
    chat_id: int
    timezone_name: str


class ChatTimezoneUpdateRequest(StrictRequestModel):
    timezone_name: str = Field(min_length=1, max_length=128)


class DeleteReminderResponse(BaseModel):
    id: int
    chat_id: int
    deleted: bool


class TmaContextResponse(BaseModel):
    auth_date: int
    user: dict[str, object] | None = None
    chat: dict[str, object]
    chat_id: int
    timezone_name: str
    chat_type: str | None = None
    start_param: str | None = None


class ReminderScheduleTypeOption(BaseModel):
    value: str
    label: str
    required_fields: list[str]


class WeekdayOption(BaseModel):
    value: str
    label: str


class CompletionRepeatIntervalOption(BaseModel):
    value: int
    label: str


class ReminderFormOptionsResponse(BaseModel):
    schedule_types: list[ReminderScheduleTypeOption]
    weekdays: list[WeekdayOption]
    month_week_numbers: list[int]
    month_days: list[int]
    completion_repeat_intervals: list[CompletionRepeatIntervalOption]
    completion_reminder_text_max_length: int
    reminder_text_max_length: int
    weather_reminder_text_max_length: int
    weather_location_max_length: int
    weather_location_max_count: int


class TmaBootstrapResponse(BaseModel):
    context: TmaContextResponse
    reminder_options: ReminderFormOptionsResponse
    active_reminders: list[ReminderResponse]


def normalize_start_at(
    start_at: datetime,
    timezone_name: str,
) -> datetime:
    timezone = ZoneInfo(timezone_name)
    if start_at.tzinfo is None:
        return start_at.replace(tzinfo=timezone)

    return start_at.astimezone(timezone)


def build_next_run_notice(
    *,
    schedule_type: str,
    start_at: datetime,
    timezone_name: str,
    next_run_at: datetime,
    interval_hours: int | None = None,
    window_start: str | None = None,
    window_end: str | None = None,
) -> str | None:
    zone = ZoneInfo(timezone_name)
    local_next = next_run_at.astimezone(zone)
    selected_time = start_at.time().replace(tzinfo=None)
    if schedule_type == "every_hours" and window_start is not None:
        candidates = [
            datetime.combine(local_next.date(), slot, tzinfo=zone)
            for slot in iter_hourly_window_times(
                interval_hours, window_start, window_end
            )
            if slot <= local_next.time()
        ]
    elif schedule_type in {"once", "every_hours"}:
        # Continuous intervals resolve a local clock time only for the first run.
        candidates = [datetime.combine(start_at.date(), selected_time, tzinfo=zone)]
    else:
        if selected_time == local_next.time():
            return None
        candidates = [
            datetime.combine(
                local_next.date() - timedelta(days=offset), selected_time, tzinfo=zone
            )
            for offset in range(3)
            if local_next.date().toordinal() > offset
        ]
    for requested in candidates:
        resolved = resolve_local_datetime(requested)
        if (
            requested.replace(tzinfo=None) == resolved.replace(tzinfo=None)
            or resolved.timestamp() != next_run_at.timestamp()
        ):
            continue
        delivery_time = resolved.strftime(
            "%d.%m.%Y в %H:%M" if resolved.date() != requested.date() else "%H:%M"
        )
        return (
            f"Из-за перевода часов {requested:%d.%m.%Y} время {requested:%H:%M} "
            f"пропускается. Напоминание запланировано на {delivery_time} "
            f"({timezone_name})."
        )
    return None


def hourly_response_fields(
    data: ReminderCreateData | ReminderReadData,
) -> dict[str, int | str | None]:
    if data.schedule_type != "every_hours":
        return {}
    return {"interval_hours": data.interval_hours, "window_end": data.window_end}


def build_reminder_response(
    reminder: ReminderReadData,
    *,
    next_run_at: datetime | None,
) -> ReminderResponse:
    response_data = {
        "id": reminder.id,
        "chat_id": reminder.chat_id,
        "reminder_text": reminder.reminder_text,
        "reminder_kind": reminder.reminder_kind,
        "delete_after_two_days": reminder.delete_after_two_days,
        "requires_completion": reminder.requires_completion,
        "repeat_interval_minutes": reminder.repeat_interval_minutes,
        "awaiting_completion": reminder.awaiting_completion,
        "schedule_type": reminder.schedule_type,
        "start_at": schedule_start_at(reminder),
        "timezone_name": reminder.timezone_name,
        "is_repeating": reminder.schedule_type != "once",
        "period": build_reminder_period(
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
        ),
        **hourly_response_fields(reminder),
        "interval_days": reminder.interval_days,
        "interval_weeks": reminder.interval_weeks,
        "day_of_week": reminder.day_of_week,
        "month_week_number": reminder.month_week_number,
        "month_day": reminder.month_day,
        "revision": reminder.revision,
    }

    if reminder.last_sent_at_utc is not None:
        response_data["last_sent_at"] = reminder.last_sent_at_utc

    if next_run_at is not None:
        response_data["next_run_at"] = next_run_at
        notice = build_next_run_notice(
            schedule_type=reminder.schedule_type,
            **hourly_fields(reminder),
            start_at=reminder.start_at,
            timezone_name=reminder.timezone_name,
            next_run_at=next_run_at,
        )
        if notice is not None:
            response_data["next_run_notice"] = notice

    return ReminderResponse(**response_data)


def build_reminder_create_data(
    request: ReminderCreateRequest,
) -> ReminderCreateData:
    start_at = normalize_start_at(request.start_at, request.timezone_name)
    schedule_start_at = get_schedule_start_at_on_or_after(
        schedule_type=request.schedule_type,
        start_at=start_at,
        day_of_week=request.day_of_week,
        month_week_number=request.month_week_number,
        month_day=request.month_day,
    )

    return ReminderCreateData(
        reminder_text=request.reminder_text,
        reminder_kind=request.reminder_kind,
        delete_after_two_days=request.delete_after_two_days,
        requires_completion=request.requires_completion,
        repeat_interval_minutes=(
            request.repeat_interval_minutes if request.requires_completion else None
        ),
        schedule_type=request.schedule_type,
        start_at=schedule_start_at,
        timezone_name=request.timezone_name,
        interval_hours=request.interval_hours,
        window_start=(
            start_at.strftime("%H:%M")
            if request.schedule_type == "every_hours" and request.window_end is not None
            else None
        ),
        window_end=request.window_end,
        interval_days=request.interval_days,
        interval_weeks=request.interval_weeks,
        day_of_week=request.day_of_week,
        month_week_number=request.month_week_number,
        month_day=request.month_day,
    )


def build_reminder_period(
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
    period_kwargs = {
        "schedule_type": schedule_type,
        "interval_days": interval_days,
        "interval_weeks": interval_weeks,
        "day_of_week": day_of_week,
        "month_week_number": month_week_number,
        "month_day": month_day,
    }

    if schedule_type == "every_hours":
        period_kwargs.update(
            interval_hours=interval_hours,
            window_start=window_start,
            window_end=window_end,
        )
    if start_at is not None:
        period_kwargs["start_at"] = start_at

    return format_period_line(**period_kwargs)


def build_reminder_preview_response(
    data: ReminderCreateData,
    *,
    next_run_at: datetime | None = None,
) -> ReminderPreviewResponse:
    response_data = {
        "reminder_text": data.reminder_text,
        "reminder_kind": data.reminder_kind,
        "delete_after_two_days": data.delete_after_two_days,
        "requires_completion": data.requires_completion,
        "repeat_interval_minutes": data.repeat_interval_minutes,
        "schedule_type": data.schedule_type,
        "start_at": schedule_start_at(data),
        "timezone_name": data.timezone_name,
        "is_repeating": data.schedule_type != "once",
        "period": (
            build_reminder_period(
                schedule_type=data.schedule_type,
                **hourly_fields(data),
                interval_days=data.interval_days,
                interval_weeks=data.interval_weeks,
                day_of_week=data.day_of_week,
                month_week_number=data.month_week_number,
                month_day=data.month_day,
                start_at=(
                    data.start_at if data.schedule_type == "yearly_date" else None
                ),
            )
            if data.schedule_type != "once"
            else None
        ),
    }

    if next_run_at is not None:
        response_data["next_run_at"] = next_run_at
        notice = build_next_run_notice(
            schedule_type=data.schedule_type,
            **hourly_fields(data),
            start_at=data.start_at,
            timezone_name=data.timezone_name,
            next_run_at=next_run_at,
        )
        if notice is not None:
            response_data["next_run_notice"] = notice

    return ReminderPreviewResponse(**response_data)


def build_created_reminder_response(
    *,
    reminder_id: int,
    chat_id: int,
    data: ReminderCreateData,
    next_run_at: datetime | None,
) -> ReminderResponse:
    response_data = {
        "id": reminder_id,
        "chat_id": chat_id,
        "reminder_text": data.reminder_text,
        "reminder_kind": data.reminder_kind,
        "delete_after_two_days": data.delete_after_two_days,
        "requires_completion": data.requires_completion,
        "repeat_interval_minutes": data.repeat_interval_minutes,
        "awaiting_completion": False,
        "schedule_type": data.schedule_type,
        "start_at": schedule_start_at(data),
        "timezone_name": data.timezone_name,
        "is_repeating": data.schedule_type != "once",
        "period": build_reminder_period(
            schedule_type=data.schedule_type,
            **hourly_fields(data),
            interval_days=data.interval_days,
            interval_weeks=data.interval_weeks,
            day_of_week=data.day_of_week,
            month_week_number=data.month_week_number,
            month_day=data.month_day,
            start_at=data.start_at if data.schedule_type == "yearly_date" else None,
        ),
        **hourly_response_fields(data),
        "interval_days": data.interval_days,
        "interval_weeks": data.interval_weeks,
        "day_of_week": data.day_of_week,
        "month_week_number": data.month_week_number,
        "month_day": data.month_day,
        "revision": 1,
    }

    if next_run_at is not None:
        response_data["next_run_at"] = next_run_at
        notice = build_next_run_notice(
            schedule_type=data.schedule_type,
            **hourly_fields(data),
            start_at=data.start_at,
            timezone_name=data.timezone_name,
            next_run_at=next_run_at,
        )
        if notice is not None:
            response_data["next_run_notice"] = notice

    return ReminderResponse(**response_data)


def build_tma_context_response(
    *,
    auth_date: int,
    user: dict[str, object] | None,
    chat: dict[str, object],
    chat_id: int,
    timezone_name: str,
    chat_type: str | None,
    start_param: str | None,
) -> TmaContextResponse:
    return TmaContextResponse(
        auth_date=auth_date,
        user=user,
        chat=chat,
        chat_id=chat_id,
        timezone_name=timezone_name,
        chat_type=chat_type,
        start_param=start_param,
    )


def build_reminder_form_options_response() -> ReminderFormOptionsResponse:
    return ReminderFormOptionsResponse(
        schedule_types=[
            ReminderScheduleTypeOption(
                value="once",
                label="Один раз",
                required_fields=[],
            ),
            ReminderScheduleTypeOption(
                value="yearly_date",
                label="Каждый год",
                required_fields=[],
            ),
            ReminderScheduleTypeOption(
                value="every_hours",
                label="Интервал в часах",
                required_fields=["interval_hours"],
            ),
            ReminderScheduleTypeOption(
                value="every_days",
                label="Интервал в днях",
                required_fields=["interval_days"],
            ),
            ReminderScheduleTypeOption(
                value="every_week",
                label="Интервал в неделях",
                required_fields=["interval_weeks", "day_of_week"],
            ),
            ReminderScheduleTypeOption(
                value="monthly_weekday",
                label="Месяц · день недели",
                required_fields=["month_week_number", "day_of_week"],
            ),
            ReminderScheduleTypeOption(
                value="monthly_day",
                label="Месяц · число",
                required_fields=["month_day"],
            ),
        ],
        weekdays=[
            WeekdayOption(value="MON", label="Понедельник"),
            WeekdayOption(value="TUE", label="Вторник"),
            WeekdayOption(value="WED", label="Среда"),
            WeekdayOption(value="THU", label="Четверг"),
            WeekdayOption(value="FRI", label="Пятница"),
            WeekdayOption(value="SAT", label="Суббота"),
            WeekdayOption(value="SUN", label="Воскресенье"),
        ],
        month_week_numbers=[1, 2, 3, 4, 5],
        month_days=[*range(1, 32), LAST_DAY_OF_MONTH],
        completion_repeat_intervals=[
            CompletionRepeatIntervalOption(value=value, label=label)
            for value, label in COMPLETION_REPEAT_INTERVAL_OPTIONS
        ],
        completion_reminder_text_max_length=COMPLETION_REMINDER_TEXT_MAX_LENGTH,
        reminder_text_max_length=REMINDER_TEXT_MAX_LENGTH,
        weather_reminder_text_max_length=WEATHER_REMINDER_TEXT_MAX_LENGTH,
        weather_location_max_length=WEATHER_LOCATION_MAX_LENGTH,
        weather_location_max_count=MAX_WEATHER_LOCATIONS,
    )


def build_tma_bootstrap_response(
    *,
    auth_date: int,
    user: dict[str, object] | None,
    chat: dict[str, object],
    chat_id: int,
    timezone_name: str,
    chat_type: str | None,
    start_param: str | None,
    active_reminders: list[ReminderResponse],
) -> TmaBootstrapResponse:
    return TmaBootstrapResponse(
        context=build_tma_context_response(
            auth_date=auth_date,
            user=user,
            chat=chat,
            chat_id=chat_id,
            timezone_name=timezone_name,
            chat_type=chat_type,
            start_param=start_param,
        ),
        reminder_options=build_reminder_form_options_response(),
        active_reminders=active_reminders,
    )
