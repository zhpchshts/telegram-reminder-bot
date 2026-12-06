from datetime import datetime, time, timedelta, timezone, tzinfo

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.schedule_calculations import resolve_local_datetime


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

        # Reminder intervals have no jitter. Exact calendar arithmetic avoids
        # the timestamp rounding/overflow of APScheduler's interval trigger.
        trigger = self.calendar_trigger
        try:
            if previous is not None:
                candidate = previous + trigger.interval
            else:
                elapsed = max(now - trigger.start_date, timedelta())
                count, remainder = divmod(elapsed, trigger.interval)
                candidate = (
                    trigger.start_date + (count + bool(remainder)) * trigger.interval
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
        if previous_fire_time is None:
            lower_bound = now.astimezone(timezone.utc)
        else:
            # Advance from the previous occurrence, even when now is much later:
            # APScheduler and startup recovery enumerate missed occurrences.
            previous_utc = previous_fire_time.astimezone(timezone.utc)
            if previous_utc == datetime.max.replace(tzinfo=timezone.utc):
                return None
            lower_bound = previous_utc + timedelta(microseconds=1)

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
