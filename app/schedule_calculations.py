import calendar
from datetime import datetime, timedelta, timezone as datetime_timezone, tzinfo
import re
from zoneinfo import ZoneInfo

from app.constants import LAST_DAY_OF_MONTH, VALID_WEEKDAYS
from app.reminder_models import ReminderReadData


def validate_hourly_window(window_start: str | None, window_end: str | None) -> None:
    if window_start is None and window_end is None:
        return
    for value in (window_start, window_end):
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value
        ):
            raise ValueError("Hourly window times must use HH:MM.")
    if window_start >= window_end:
        raise ValueError(
            "window_end must be later than the start time on the same day."
        )


def resolve_local_datetime(
    value: datetime,
    timezone: tzinfo | None = None,
) -> datetime:
    """Resolve wall-clock fields: first fold, or the first valid time after a gap.

    This deliberately does not convert an existing offset to another timezone:
    persisted reminder anchors contain the user's selected local date and time.
    Keep that anchor unchanged and resolve each occurrence independently.
    """
    local_timezone = timezone or value.tzinfo
    if local_timezone is None:
        return value

    wall_time = value.replace(tzinfo=None, fold=0)

    def roundtrip(candidate: datetime, *, fold: int = 0) -> datetime:
        return (
            candidate.replace(tzinfo=local_timezone, fold=fold)
            .astimezone(datetime_timezone.utc)
            .astimezone(local_timezone)
        )

    first = roundtrip(wall_time)
    if first.replace(tzinfo=None) == wall_time:
        return first

    # A gap's two hypothetical offsets bracket the missing local time. Find
    # the transition boundary, rather than keeping minutes (02:30 -> 03:30).
    upper = min(
        candidate.replace(tzinfo=None)
        for candidate in (first, roundtrip(wall_time, fold=1))
        if candidate.replace(tzinfo=None) > wall_time
    )
    lower = wall_time
    while upper - lower > timedelta(microseconds=1):
        middle = lower + (upper - lower) // 2
        if roundtrip(middle).replace(tzinfo=None) == middle:
            upper = middle
        else:
            lower = middle
    return roundtrip(upper)


def resolve_once_run_at(
    start_at: datetime,
    job_timezone: ZoneInfo,
    tracking_started_at_utc: datetime | None,
) -> datetime:
    first = resolve_local_datetime(start_at, job_timezone)
    if tracking_started_at_utc is None or start_at.tzinfo is None:
        return first

    # A stored offset can identify the second fold. Keep it when the first
    # occurrence was already past at the start of this reminder revision.
    stored = start_at.astimezone(job_timezone)
    if (
        stored.fold == 1
        and stored.replace(tzinfo=None) == start_at.replace(tzinfo=None)
        and first.astimezone(datetime_timezone.utc)
        < tracking_started_at_utc
        <= stored.astimezone(datetime_timezone.utc)
    ):
        return stored
    return first


def get_equivalent_occurrence_times(
    reminder: ReminderReadData, scheduled_for_utc: datetime
) -> tuple[datetime, ...]:
    """Find legacy/new UTC keys for the same nominal calendar occurrence.

    The result is symmetric so a durable retry and a new scheduler callback
    reuse the same claim. No stored reminder or delivery fields are changed.
    """
    if reminder.schedule_type == "every_hours":
        # Hourly schedules have no legacy calendar keys, even during a fold.
        return ()
    zone = ZoneInfo(reminder.timezone_name)
    anchor = reminder.start_at
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=zone)
    anchor_wall = anchor.replace(tzinfo=None, fold=0)
    anchor_utc = anchor.astimezone(datetime_timezone.utc)
    target = scheduled_for_utc.astimezone(datetime_timezone.utc)
    schedule_type = reminder.schedule_type
    interval_days = (
        reminder.interval_days
        if schedule_type == "every_days"
        else 7 * (reminder.interval_weeks or 0)
    )

    def is_occurrence(nominal: datetime) -> bool:
        if nominal < anchor_wall:
            return False
        days = (nominal.date() - anchor_wall.date()).days
        if schedule_type == "once":
            return nominal == anchor_wall
        if schedule_type in {"every_days", "every_week"}:
            return bool(interval_days and days % interval_days == 0)
        if schedule_type == "monthly_day":
            day = reminder.month_day
            if day == LAST_DAY_OF_MONTH:
                day = calendar.monthrange(nominal.year, nominal.month)[1]
            return nominal.day == day
        if schedule_type == "monthly_weekday":
            return (
                nominal.weekday() == VALID_WEEKDAYS.get(reminder.day_of_week)
                and (nominal.day - 1) // 7 + 1 == reminder.month_week_number
            )
        return schedule_type == "yearly_date" and (nominal.month, nominal.day) == (
            anchor_wall.month,
            anchor_wall.day,
        )

    nominal_time = anchor_wall.time()
    if schedule_type not in {"once", "every_days", "every_week"}:
        nominal_time = nominal_time.replace(second=0, microsecond=0)
    local_date = target.astimezone(zone).date()
    groups: dict[datetime, tuple[datetime, set[datetime]]] = {}
    # Offsets are bounded by 24h; include nearby skipped/repeated local dates,
    # rather than assuming that an old UTC key has the same local date.
    for day_offset in range(-3, 4):
        try:
            nominal = datetime.combine(
                local_date + timedelta(days=day_offset), nominal_time
            )
            if not is_occurrence(nominal):
                continue
            canonical = resolve_local_datetime(nominal, zone).astimezone(
                datetime_timezone.utc
            )
            if schedule_type == "once":
                legacy = {anchor_utc}
            elif schedule_type in {"every_days", "every_week"}:
                legacy = {anchor_utc + (nominal - anchor_wall)}
            else:
                first = nominal.replace(tzinfo=zone, fold=0).astimezone(
                    datetime_timezone.utc
                )
                legacy = {first}
                second = nominal.replace(tzinfo=zone, fold=1).astimezone(
                    datetime_timezone.utc
                )
                if second.astimezone(zone).replace(tzinfo=None) == nominal:
                    legacy.add(second)
            groups[nominal] = (
                canonical,
                {canonical} | {value for value in legacy if value >= anchor_utc},
            )
        except OverflowError:
            continue

    exact_canonical = {
        nominal for nominal, (canonical, _) in groups.items() if canonical == target
    }
    equivalents: set[datetime] = set()
    for nominal, (canonical, values) in groups.items():
        if target not in values or (exact_canonical and nominal not in exact_canonical):
            continue
        for value in values:
            # A historical whole-day offset jump can make an old key identical
            # to a DIFFERENT new occurrence. Without generation metadata it is
            # ambiguous: preserve the exact key instead of merging events.
            if any(
                other_canonical == value and other_canonical != canonical
                for other_canonical, _ in groups.values()
            ):
                continue
            equivalents.add(value)
    return tuple(sorted(equivalents - {target}))


def parse_time(time_text: str):
    return datetime.strptime(time_text, "%H:%M").time()


def parse_datetime(
    date_text: str,
    time_text: str,
    timezone: tzinfo | None = None,
) -> datetime:
    parsed_date = datetime.strptime(date_text, "%Y-%m-%d").date()

    return datetime.combine(
        parsed_date,
        parse_time(time_text),
        tzinfo=timezone,
    )


def get_nearest_future_datetime_for_time(
    time_text: str,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
) -> datetime:
    current_time = now or datetime.now(timezone)

    candidate = datetime.combine(
        current_time.date(),
        parse_time(time_text),
        tzinfo=current_time.tzinfo,
    )

    return candidate if candidate > current_time else candidate + timedelta(days=1)


def get_nearest_future_weekday_datetime(
    day_of_week: str,
    time_text: str,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
) -> datetime:
    current_time = now or datetime.now(timezone)
    target_weekday = VALID_WEEKDAYS[day_of_week]
    days_ahead = (target_weekday - current_time.weekday()) % 7

    candidate = datetime.combine(
        current_time.date() + timedelta(days=days_ahead),
        parse_time(time_text),
        tzinfo=current_time.tzinfo,
    )

    return candidate if candidate > current_time else candidate + timedelta(days=7)


def get_first_weekday_datetime_on_or_after_date(
    day_of_week: str,
    date_text: str,
    time_text: str,
    timezone: tzinfo | None = None,
) -> datetime:
    start_date = datetime.strptime(date_text, "%Y-%m-%d").date()
    target_weekday = VALID_WEEKDAYS[day_of_week]
    days_ahead = (target_weekday - start_date.weekday()) % 7

    return datetime.combine(
        start_date + timedelta(days=days_ahead),
        parse_time(time_text),
        tzinfo=timezone,
    )


def get_yearly_datetime_on_or_after(
    *,
    selected_start_at: datetime,
    lower_bound: datetime,
) -> datetime:
    for year in range(lower_bound.year, lower_bound.year + 9):
        try:
            candidate = datetime(
                year,
                selected_start_at.month,
                selected_start_at.day,
                selected_start_at.hour,
                selected_start_at.minute,
                selected_start_at.second,
                selected_start_at.microsecond,
                tzinfo=lower_bound.tzinfo,
            )
        except ValueError:
            continue

        if candidate >= lower_bound:
            return candidate

    raise RuntimeError("Could not find yearly date occurrence.")


def get_month_day_range_for_week_number(month_week_number: int) -> str:
    start_day = (month_week_number - 1) * 7 + 1
    end_day = min(month_week_number * 7, 31)

    return f"{start_day}-{end_day}"


def add_months(year: int, month: int, months_to_add: int) -> tuple[int, int]:
    total_months = year * 12 + (month - 1) + months_to_add

    return total_months // 12, total_months % 12 + 1


def find_nth_weekday_in_month(
    year: int,
    month: int,
    month_week_number: int,
    day_of_week: str,
    time_text: str,
    timezone: tzinfo | None = None,
) -> datetime | None:
    target_weekday = VALID_WEEKDAYS[day_of_week]
    _, days_in_month = calendar.monthrange(year, month)

    occurrence_number = 0

    for day in range(1, days_in_month + 1):
        candidate_date = datetime(year, month, day)

        if candidate_date.weekday() != target_weekday:
            continue

        occurrence_number += 1

        if occurrence_number == month_week_number:
            return datetime.combine(
                candidate_date.date(),
                parse_time(time_text),
                tzinfo=timezone,
            )

    return None


def get_nearest_monthly_weekday_datetime(
    month_week_number: int,
    day_of_week: str,
    time_text: str,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
) -> datetime:
    return get_monthly_weekday_datetime_on_or_after(
        month_week_number=month_week_number,
        day_of_week=day_of_week,
        time_text=time_text,
        lower_bound=now or datetime.now(timezone),
    )


def get_monthly_weekday_datetime_on_or_after(
    month_week_number: int,
    day_of_week: str,
    time_text: str,
    lower_bound: datetime,
) -> datetime:
    for months_to_add in range(60):
        year, month = add_months(
            year=lower_bound.year,
            month=lower_bound.month,
            months_to_add=months_to_add,
        )

        candidate = find_nth_weekday_in_month(
            year=year,
            month=month,
            month_week_number=month_week_number,
            day_of_week=day_of_week,
            time_text=time_text,
            timezone=lower_bound.tzinfo,
        )

        if candidate and candidate >= lower_bound:
            return candidate

    raise RuntimeError("Could not find monthly weekday occurrence.")


def get_nearest_monthly_day_datetime(
    month_day: int,
    time_text: str,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
) -> datetime:
    return get_monthly_day_datetime_on_or_after(
        month_day=month_day,
        time_text=time_text,
        lower_bound=now or datetime.now(timezone),
    )


def get_monthly_day_datetime_on_or_after(
    month_day: int,
    time_text: str,
    lower_bound: datetime,
) -> datetime:
    for months_to_add in range(60):
        year, month = add_months(
            year=lower_bound.year,
            month=lower_bound.month,
            months_to_add=months_to_add,
        )

        _, days_in_month = calendar.monthrange(year, month)

        if month_day > days_in_month:
            continue

        target_day = days_in_month if month_day == LAST_DAY_OF_MONTH else month_day
        candidate = datetime.combine(
            datetime(year, month, target_day).date(),
            parse_time(time_text),
            tzinfo=lower_bound.tzinfo,
        )

        if candidate >= lower_bound:
            return candidate

    raise RuntimeError("Could not find monthly day occurrence.")


def get_schedule_start_at_on_or_after(
    *,
    schedule_type: str,
    start_at: datetime,
    day_of_week: str | None = None,
    month_week_number: int | None = None,
    month_day: int | None = None,
) -> datetime:
    time_text = start_at.strftime("%H:%M")

    if schedule_type == "every_week":
        if day_of_week is None:
            return start_at

        return get_first_weekday_datetime_on_or_after_date(
            day_of_week=day_of_week,
            date_text=start_at.strftime("%Y-%m-%d"),
            time_text=time_text,
            timezone=start_at.tzinfo,
        )

    if schedule_type == "monthly_weekday":
        if month_week_number is None or day_of_week is None:
            return start_at

        return get_monthly_weekday_datetime_on_or_after(
            month_week_number=month_week_number,
            day_of_week=day_of_week,
            time_text=time_text,
            lower_bound=start_at,
        )

    if schedule_type == "monthly_day":
        if month_day is None:
            return start_at

        return get_monthly_day_datetime_on_or_after(
            month_day=month_day,
            time_text=time_text,
            lower_bound=start_at,
        )

    return start_at
