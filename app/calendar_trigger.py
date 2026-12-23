from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.schedule_calculations import resolve_local_datetime, validate_hourly_window


def _next_interval_time(
    start: datetime, interval: timedelta, now: datetime
) -> datetime:
    # Exact calendar arithmetic avoids timestamp rounding on long intervals.
    elapsed = max(now - start, timedelta())
    count, remainder = divmod(elapsed, interval)
    return start + (count + bool(remainder)) * interval


def _search_start(
    previous_fire_time: datetime | None, now: datetime
) -> datetime | None:
    if previous_fire_time is None:
        return now.astimezone(timezone.utc)
    # Advance from the previous occurrence, even when now is much later:
    # APScheduler and startup recovery enumerate missed occurrences.
    previous_utc = previous_fire_time.astimezone(timezone.utc)
    if previous_utc == datetime.max.replace(tzinfo=timezone.utc):
        return None
    return previous_utc + timedelta(microseconds=1)


def iter_hourly_window_times(
    interval_hours: int, window_start: str, window_end: str
) -> Iterator[time]:
    """Yield nominal wall times in the inclusive daily window."""
    start, end = time.fromisoformat(window_start), time.fromisoformat(window_end)
    for hour in range(start.hour, end.hour + 1, interval_hours):
        slot = time(hour, start.minute)
        if slot <= end:
            yield slot


def resolve_hourly_start_at(start_at: datetime, job_timezone: ZoneInfo) -> datetime:
    """Preserve an explicit second occurrence for an elapsed-hours schedule."""
    if start_at.tzinfo is not None:
        stored = start_at.astimezone(timezone.utc).astimezone(job_timezone)
        if stored.fold and stored.replace(tzinfo=None) == start_at.replace(tzinfo=None):
            return stored
    return resolve_local_datetime(start_at, job_timezone)


def is_within_hourly_window(
    now: datetime, zone: ZoneInfo, window_start: str, window_end: str
) -> bool:
    local = now.astimezone(zone)
    if not window_start <= local.strftime("%H:%M") <= window_end:
        return False
    if not local.fold:
        return True

    # The second pass through a repeated hour must not reopen a closed window.
    # Include the entire first occurrence of the end minute.
    first_end = datetime.combine(local.date(), time.fromisoformat(window_end), zone)
    return local.astimezone(timezone.utc) - first_end < timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class _HourlyReminderTrigger(BaseTrigger):
    start_utc: datetime
    interval: timedelta
    timezone: ZoneInfo
    slots: tuple[time, ...]
    window_end: time | None

    def get_next_fire_time(
        self, previous_fire_time: datetime | None, now: datetime
    ) -> datetime | None:
        lower_bound = _search_start(previous_fire_time, now)
        if lower_bound is None:
            return None

        try:
            if self.window_end is None:
                # Use elapsed hours across midnight and both DST transitions.
                candidate = _next_interval_time(
                    self.start_utc, self.interval, lower_bound
                )
                return candidate.astimezone(self.timezone)

            lower_bound = max(lower_bound, self.start_utc)
            day = lower_bound.astimezone(self.timezone).date()
            while True:
                for slot in self.slots:
                    try:
                        candidate = resolve_local_datetime(
                            datetime.combine(day, slot), self.timezone
                        )
                    except OverflowError:
                        # A slot before year 1 in UTC can have a valid successor.
                        if day.year == 1:
                            continue
                        return None
                    # A DST gap can shift a slot beyond the end of the window.
                    if candidate.date() != day or candidate.time() > self.window_end:
                        break
                    if candidate.astimezone(timezone.utc) >= lower_bound:
                        return candidate
                day += timedelta(days=1)
        except OverflowError:
            return None


def build_hourly_trigger(
    *,
    start_at: datetime,
    interval_hours: int | None,
    window_start: str | None,
    window_end: str | None,
    job_timezone: ZoneInfo,
) -> BaseTrigger:
    if interval_hours is None or interval_hours < 1:
        raise ValueError("interval_hours must be greater than or equal to 1.")
    validate_hourly_window(window_start, window_end)
    slots = ()
    if window_start is not None and window_end is not None:
        slots = tuple(
            iter_hourly_window_times(interval_hours, window_start, window_end)
        )
        start = resolve_local_datetime(start_at, job_timezone)
    else:
        start = resolve_hourly_start_at(start_at, job_timezone)
    return _HourlyReminderTrigger(
        start_utc=start.astimezone(timezone.utc),
        interval=timedelta(hours=interval_hours),
        timezone=job_timezone,
        slots=slots,
        window_end=time.fromisoformat(window_end) if window_end is not None else None,
    )


def is_current_hourly_occurrence(
    *,
    scheduled_for_utc: datetime,
    now: datetime,
    timezone_name: str,
    interval_hours: int | None,
    window_start: str | None,
    window_end: str | None,
) -> bool:
    """An old retry or completion repeat must not compete with the next slot."""
    if interval_hours is None:
        return True
    if window_start is None:
        return now - scheduled_for_utc < timedelta(hours=interval_hours)

    zone = ZoneInfo(timezone_name)
    local_now = now.astimezone(zone)
    scheduled = scheduled_for_utc.astimezone(zone)
    if local_now.date() != scheduled.date() or not is_within_hourly_window(
        now, zone, window_start, window_end
    ):
        return False

    trigger = build_hourly_trigger(
        start_at=scheduled,
        interval_hours=interval_hours,
        window_start=window_start,
        window_end=window_end,
        job_timezone=zone,
    )
    following = trigger.get_next_fire_time(scheduled_for_utc, now)
    return following is None or following.astimezone(timezone.utc) > now


class CalendarReminderTrigger(BaseTrigger):
    """Map a timezone-free calendar onto one real instant per occurrence.

    The inner trigger uses UTC solely as a calendar of nominal local fields.
    Its dates retain the stored anchor and cannot drift after a DST transition.
    """

    def __init__(self, calendar_trigger: BaseTrigger, local_timezone: tzinfo) -> None:
        self.calendar_trigger = calendar_trigger
        self.timezone = local_timezone

    def _next_calendar_time(
        self, previous: datetime | None, now: datetime
    ) -> datetime | None:
        if not isinstance(self.calendar_trigger, IntervalTrigger):
            return self.calendar_trigger.get_next_fire_time(previous, now)

        trigger = self.calendar_trigger
        try:
            if previous is not None:
                candidate = previous + trigger.interval
            else:
                candidate = _next_interval_time(
                    trigger.start_date, trigger.interval, now
                )
        except OverflowError:
            return None
        if trigger.end_date is not None and candidate > trigger.end_date:
            return None
        return candidate

    def get_next_fire_time(
        self,
        previous_fire_time: datetime | None,
        now: datetime,
    ) -> datetime | None:
        lower_bound = _search_start(previous_fire_time, now)
        if lower_bound is None:
            return None

        try:
            local_date = lower_bound.astimezone(self.timezone).date()
        except OverflowError:
            # At the supported datetime bounds the corresponding local date
            # can lie outside years 1..9999. Clamp only the search calendar.
            local_date = lower_bound.date()
        # UTC offsets are strictly between -24h and +24h. Looking back two
        # calendar days also covers gaps that skip a whole local date.
        search_from = datetime.combine(
            local_date - timedelta(days=min(2, local_date.toordinal() - 1)),
            time(),
            timezone.utc,
        )
        candidate = self._next_calendar_time(None, search_from)
        while candidate is not None:
            try:
                resolved = resolve_local_datetime(candidate, self.timezone)
            except OverflowError:
                # A local occurrence beyond the representable UTC range cannot
                # be delivered; an early year-1 candidate may still have a successor.
                if candidate.year != 1:
                    return None
                candidate = self._next_calendar_time(candidate, candidate)
                continue
            if resolved.astimezone(timezone.utc) >= lower_bound:
                return resolved
            candidate = self._next_calendar_time(candidate, candidate)
        return None

    def __str__(self) -> str:
        return f"calendar[{self.calendar_trigger}, timezone={self.timezone}]"
