"""iCloud Calendar service via CalDAV (with recurring event expansion + sample mock data)."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Optional

from src.models import CalendarEvent, ICloudConfig, TaskItem

logger = logging.getLogger(__name__)


def build_sample_events(now: Optional[datetime] = None) -> list[CalendarEvent]:
    now = now or datetime.now()
    today = now.date()
    tomorrow = today + timedelta(days=1)
    day_after = today + timedelta(days=2)
    return [
        CalendarEvent(
            uid="sample-1",
            title="Morning Standup",
            start=datetime.combine(today, time(9, 0)),
            end=datetime.combine(today, time(10, 0)),
            location="Video Call",
            calendar_name="Work",
        ),
        CalendarEvent(
            uid="sample-2",
            title="Lunch with Alex",
            start=datetime.combine(today, time(12, 30)),
            end=datetime.combine(today, time(14, 0)),
            location="Bistro Corner",
            calendar_name="Personal",
        ),
        CalendarEvent(
            uid="sample-3",
            title="Dentist Appointment",
            start=datetime.combine(today, time(16, 0)),
            end=datetime.combine(today, time(17, 15)),
            location="Main Street Clinic",
            calendar_name="Personal",
        ),
        CalendarEvent(
            uid="sample-4",
            title="Project Hardware Assembly",
            start=datetime.combine(tomorrow, time(0, 0)),
            all_day=True,
            calendar_name="Projects",
        ),
        CalendarEvent(
            uid="sample-5",
            title="Design Workshop",
            start=datetime.combine(tomorrow, time(10, 30)),
            end=datetime.combine(tomorrow, time(12, 30)),
            location="Studio B",
            calendar_name="Work",
        ),
        CalendarEvent(
            uid="sample-6",
            title="Gym Session",
            start=datetime.combine(tomorrow, time(17, 30)),
            end=datetime.combine(tomorrow, time(19, 0)),
            location="Fitness Club",
            calendar_name="Personal",
        ),
        CalendarEvent(
            uid="sample-7",
            title="Coffee Catch-Up",
            start=datetime.combine(day_after, time(11, 0)),
            end=datetime.combine(day_after, time(12, 0)),
            location="Roastery",
            calendar_name="Personal",
        ),
        CalendarEvent(
            uid="sample-8",
            title="Sprint Planning",
            start=datetime.combine(day_after, time(14, 0)),
            end=datetime.combine(day_after, time(16, 0)),
            location="Room 204",
            calendar_name="Work",
        ),
    ]


def _normalize_dt(value) -> tuple[datetime, bool]:
    """Normalize icalendar DTSTART/DTEND into naive local datetime + all_day flag."""
    local_tz = datetime.now().astimezone().tzinfo
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            local_dt = value.astimezone(local_tz).replace(tzinfo=None)
        else:
            local_dt = value
        return local_dt, False
    if isinstance(value, date):
        return datetime.combine(value, time(0, 0)), True
    return datetime.now(), False


def _fetch_caldav_sync(config: ICloudConfig) -> list[CalendarEvent]:
    import caldav  # type: ignore[import-untyped]
    import icalendar  # type: ignore[import-untyped]
    import recurring_ical_events  # type: ignore[import-untyped]

    local_tz = datetime.now().astimezone().tzinfo
    start_dt = datetime.combine(date.today(), time(0, 0)).replace(tzinfo=local_tz)
    end_dt = start_dt + timedelta(days=max(1, config.days_ahead) + 1)

    client = caldav.DAVClient(
        url=config.caldav_url or "https://caldav.icloud.com/",
        username=config.username,
        password=config.app_password,
    )
    principal = client.principal()
    calendars = principal.calendars()

    allowed = {name.strip().lower() for name in config.calendar_names if name.strip()}
    events: list[CalendarEvent] = []

    for cal in calendars:
        cal_name = getattr(cal, "name", "") or ""
        if allowed and cal_name.strip().lower() not in allowed:
            continue
        try:
            raw_results = cal.search(start=start_dt, end=end_dt, event=True, expand=False)
        except Exception as exc:
            logger.warning("Failed searching calendar '%s': %s", cal_name, exc)
            continue

        for item in raw_results:
            try:
                ical = icalendar.Calendar.from_ical(item.data)
                expanded = recurring_ical_events.of(ical).between(start_dt, end_dt)
            except Exception:
                continue

            for comp in expanded:
                dtstart = comp.get("DTSTART")
                if not dtstart:
                    continue
                start_val, is_all_day = _normalize_dt(dtstart.dt)
                dtend = comp.get("DTEND")
                end_val = None
                if dtend:
                    end_val, _ = _normalize_dt(dtend.dt)

                events.append(
                    CalendarEvent(
                        uid=str(comp.get("UID", "")),
                        title=str(comp.get("SUMMARY", "Untitled Event")),
                        start=start_val,
                        end=end_val,
                        all_day=is_all_day,
                        location=str(comp.get("LOCATION", "") or ""),
                        calendar_name=cal_name,
                    )
                )

    events.sort(key=lambda e: (e.start, not e.all_day, e.title.lower()))
    return events


async def fetch_calendar_events(config: ICloudConfig) -> tuple[list[CalendarEvent], bool]:
    """Return (events, is_sample_data)."""
    if not config.caldav_enabled or not config.username.strip() or not config.app_password.strip():
        if config.use_sample_data_when_unconfigured:
            return build_sample_events(), True
        return [], False

    events = await asyncio.to_thread(_fetch_caldav_sync, config)
    return events, False


def _fetch_caldav_todos_sync(config: ICloudConfig) -> list[TaskItem]:
    """Fetch VTODO reminder items over CalDAV (works for legacy iCloud Reminders or CalDAV servers)."""
    import caldav  # type: ignore[import-untyped]
    import icalendar  # type: ignore[import-untyped]

    client = caldav.DAVClient(
        url=config.caldav_url or "https://caldav.icloud.com/",
        username=config.username,
        password=config.app_password,
    )
    principal = client.principal()
    calendars = principal.calendars()

    tasks: list[TaskItem] = []
    for cal in calendars:
        cal_name = getattr(cal, "name", "") or "iCloud"
        try:
            raw_todos = cal.todos(include_completed=False)
        except Exception:
            continue
        for item in raw_todos:
            try:
                ical = icalendar.Calendar.from_ical(item.data)
            except Exception:
                continue
            for comp in ical.walk("VTODO"):
                title = str(comp.get("SUMMARY", "")).strip()
                if not title:
                    continue
                status = str(comp.get("STATUS", "")).upper()
                completed = status == "COMPLETED" or bool(comp.get("COMPLETED"))
                due_prop = comp.get("DUE")
                due_date = None
                due_time = None
                if due_prop:
                    dt_val, is_all_day = _normalize_dt(due_prop.dt)
                    due_date = dt_val.date().isoformat()
                    if not is_all_day:
                        due_time = dt_val.strftime("%H:%M")
                tasks.append(
                    TaskItem(
                        id=f"cd-{comp.get('UID', title)}",
                        title=title,
                        notes=str(comp.get("DESCRIPTION", "") or ""),
                        source="caldav",
                        due_date=due_date,
                        due_time=due_time,
                        completed=completed,
                        priority=int(comp.get("PRIORITY", 0) or 0),
                        list_name=cal_name,
                    )
                )
    return tasks


async def fetch_caldav_reminders(config: ICloudConfig) -> list[TaskItem]:
    if (
        not config.caldav_enabled
        or not config.caldav_reminders_enabled
        or not config.username.strip()
        or not config.app_password.strip()
    ):
        return []
    return await asyncio.to_thread(_fetch_caldav_todos_sync, config)
