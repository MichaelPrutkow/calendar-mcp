# type: ignore
import json
import threading
from datetime import datetime, time, timedelta
from hashlib import sha1
from importlib.metadata import version
from typing import Annotated, Literal

import EventKit
from Foundation import NSURL, NSDate, NSDateComponents, NSDateComponentUndefined, NSTimeZone
from mcp.server.mcpserver import Context, Elicit, ElicitationResult, MCPServer, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

store = EventKit.EKEventStore.alloc().init()

EVENTS = EventKit.EKEntityTypeEvent
REMINDERS = EventKit.EKEntityTypeReminder

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
CREATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
UPDATE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

Frequency = Literal["daily", "weekly", "monthly", "yearly"]
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
Priority = Literal["none", "high", "medium", "low"]
Span = Literal["this", "future", "all"]

FREQUENCIES = {
    "daily": EventKit.EKRecurrenceFrequencyDaily,
    "weekly": EventKit.EKRecurrenceFrequencyWeekly,
    "monthly": EventKit.EKRecurrenceFrequencyMonthly,
    "yearly": EventKit.EKRecurrenceFrequencyYearly,
}
WEEKDAYS = {
    "mon": EventKit.EKMonday,
    "tue": EventKit.EKTuesday,
    "wed": EventKit.EKWednesday,
    "thu": EventKit.EKThursday,
    "fri": EventKit.EKFriday,
    "sat": EventKit.EKSaturday,
    "sun": EventKit.EKSunday,
}
PRIORITIES = {"none": 0, "high": 1, "medium": 5, "low": 9}
UNITS = {v: unit for v, unit in zip(FREQUENCIES.values(), ("day", "week", "month", "year"))}
PARTICIPATION = ("unknown", "pending", "accepted", "declined", "tentative", "delegated", "completed", "in process")
SPAN_TEXT = {"this": "only this occurrence", "future": "this and all later occurrences", "all": "the whole series"}

Notes = Annotated[str | None, Field(description="Free text notes.")]
Alerts = Annotated[
    list[Annotated[int, Field(ge=0)]] | None,
    Field(description="Alerts as minutes before the start, e.g. [15, 1440]. 0 alerts at the start."),
]
Query = Annotated[str | None, Field(description="Only items whose title, location or notes contain this text.")]
Repeat = Annotated[Frequency | None, Field(description="Repeat frequency. Omit for a one-off.")]
RepeatInterval = Annotated[int, Field(ge=1, description="Repeat every n days/weeks/months/years.")]
RepeatDays = Annotated[list[Weekday] | None, Field(description="Weekdays for weekly repeats.")]
RepeatUntil = Annotated[str | None, Field(description="Last date of the series. Use this or repeat_count.")]
RepeatCount = Annotated[int | None, Field(ge=1, description="Number of occurrences. Use this or repeat_until.")]
EventSpan = Annotated[
    Span,
    Field(
        description="For recurring events: this occurrence, this and all later ones, or the whole series. "
        "A series that was changed with 'future' before is two separate series."
    ),
]
ConfirmCode = Annotated[
    str | None,
    Field(description="Leave out. Only if this tool returned a code: that code, once the user agreed in chat."),
]


class Confirmation(BaseModel):
    delete: bool = Field(True, title="Delete permanently", description="This cannot be undone.")


TOOLS: list[Tool] = []
_authorized = set()


def slim(node, is_properties=False):
    """Drop schema noise that costs a model tokens: titles, null alternatives and null defaults."""
    if isinstance(node, list):
        return [slim(n) for n in node]
    if not isinstance(node, dict):
        return node
    if is_properties:
        return {name: slim(schema) for name, schema in node.items()}
    node = {k: slim(v, k == "properties") for k, v in node.items() if k != "title" and (k, v) != ("default", None)}
    options = [o for o in node.pop("anyOf", []) if o != {"type": "null"}]
    if len(options) == 1:
        return options[0] | node
    return node | {"anyOf": options} if options else node


def tool(title: str, annotations: ToolAnnotations):
    """Register a tool with a slim input schema. Results are plain text, so nothing is sent twice."""

    def register(fn):
        entry = Tool.from_function(fn, title=title, annotations=annotations, structured_output=False)
        entry.parameters = slim(entry.parameters)
        TOOLS.append(entry)
        return fn

    return register


def dumps(data) -> str:
    """Compact JSON without empty fields."""
    if isinstance(data, list):
        return "[" + ",".join(dumps(item) for item in data) + "]"
    data = {key: value for key, value in data.items() if value not in (None, "", [])}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def wait_for(call, *args):
    done = threading.Event()
    result = []

    def callback(*values):
        result.extend(values)
        done.set()

    call(*args, callback)
    if not done.wait(60):
        raise ToolError("No response from EventKit.")
    return result


def ensure_access(entity_type):
    if entity_type in _authorized:
        return
    if entity_type == EVENTS:
        name, request = "Calendars", store.requestFullAccessToEventsWithCompletion_
    else:
        name, request = "Reminders", store.requestFullAccessToRemindersWithCompletion_
    granted, _ = wait_for(request)
    if not granted:
        raise ToolError(
            f"No access to {name}. Allow full access for the app running this server "
            f"in System Settings > Privacy & Security > {name}."
        )
    _authorized.add(entity_type)


def parse_date(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise ToolError(f"Invalid date '{value}'. Use ISO-8601, e.g. 2026-10-17 or 2026-10-17T16:30.") from None


def parse_local(value: str | None) -> datetime:
    if not value:
        return datetime.now()
    date = parse_date(value)
    return date.astimezone().replace(tzinfo=None) if date.tzinfo else date


def is_date_only(value: str) -> bool:
    return len(value) == 10


def to_nsdate(value: datetime) -> NSDate:
    return NSDate.dateWithTimeIntervalSince1970_(value.timestamp())


def to_datetime(date: NSDate) -> datetime:
    return datetime.fromtimestamp(date.timeIntervalSince1970())


def to_iso(date: NSDate, date_only: bool = False) -> str:
    value = to_datetime(date)
    return value.date().isoformat() if date_only else value.isoformat(timespec="minutes")


def to_components(value: str) -> NSDateComponents:
    date = parse_date(value)
    if date.tzinfo:
        date = date.astimezone()
    components = NSDateComponents.alloc().init()
    components.setYear_(date.year)
    components.setMonth_(date.month)
    components.setDay_(date.day)
    if not is_date_only(value):
        components.setHour_(date.hour)
        components.setMinute_(date.minute)
    return components


def from_components(components) -> str | None:
    if components is None:
        return None
    date = f"{components.year():04d}-{components.month():02d}-{components.day():02d}"
    if components.hour() == NSDateComponentUndefined:
        return date
    return f"{date}T{components.hour():02d}:{components.minute():02d}"


def priority_name(value: int) -> Priority:
    if value == 0:
        return "none"
    if value < 5:
        return "high"
    return "medium" if value == 5 else "low"


def matches(query: str | None, item) -> bool:
    if not query:
        return True
    return any(query.casefold() in (text or "").casefold() for text in (item.title(), item.location(), item.notes()))


def calendar_name(calendar, entity_type) -> str:
    """The title, plus the account when two calendars share a title, e.g. 'Work (iCloud)'."""
    title = calendar.title()
    shared = sum(c.title() == title for c in store.calendarsForEntityType_(entity_type)) > 1
    return f"{title} ({calendar.source().title()})" if shared else title


def find_calendar(name: str, entity_type):
    calendars = store.calendarsForEntityType_(entity_type)
    exact = [c for c in calendars if calendar_name(c, entity_type).casefold() == name.casefold()]
    found = exact or [c for c in calendars if c.title().casefold() == name.casefold()]
    if not found or (len(found) > 1 and not exact):
        problem = "exists in several accounts" if found else "not found"
        names = ", ".join(calendar_name(c, entity_type) for c in calendars)
        raise ToolError(f"'{name}' {problem}. Available: {names}")
    return found[0]


def describe_calendars(entity_type, default) -> str:
    default_id = default.calendarIdentifier() if default else None
    return dumps(
        [
            {
                "title": calendar_name(c, entity_type),
                "account": c.source().title(),
                "read_only": not c.allowsContentModifications() or None,
                "default": c.calendarIdentifier() == default_id or None,
            }
            for c in store.calendarsForEntityType_(entity_type)
        ]
    )


def recurrence_rule(repeat, interval, days, until, count):
    if until and count:
        raise ToolError("Use either repeat_until or repeat_count, not both.")
    end = None
    if until:
        last = parse_date(until)
        if is_date_only(until):
            last += timedelta(days=1, seconds=-1)
        end = EventKit.EKRecurrenceEnd.recurrenceEndWithEndDate_(to_nsdate(last))
    elif count:
        end = EventKit.EKRecurrenceEnd.recurrenceEndWithOccurrenceCount_(count)
    weekdays = [EventKit.EKRecurrenceDayOfWeek.dayOfWeek_(WEEKDAYS[d]) for d in days] if days else None
    return EventKit.EKRecurrenceRule.alloc().initRecurrenceWithFrequency_interval_daysOfTheWeek_daysOfTheMonth_monthsOfTheYear_weeksOfTheYear_daysOfTheYear_setPositions_end_(
        FREQUENCIES[repeat], interval, weekdays, None, None, None, None, None, end
    )


def describe_repeat(item) -> str | None:
    """Recurrence in words, e.g. 'every 2 weeks on mon, wed until 2027-01-31'."""
    rules = item.recurrenceRules()
    if not rules:
        return None
    rule = rules[0]
    unit = UNITS[rule.frequency()]
    text = f"every {unit}" if rule.interval() == 1 else f"every {rule.interval()} {unit}s"
    if rule.daysOfTheWeek():
        names = {number: name for name, number in WEEKDAYS.items()}
        text += " on " + ", ".join(names[d.dayOfTheWeek()] for d in rule.daysOfTheWeek())
    end = rule.recurrenceEnd()
    if end and end.endDate():
        text += f" until {to_iso(end.endDate(), date_only=True)}"
    elif end and end.occurrenceCount():
        text += f", {end.occurrenceCount()} time{'' if end.occurrenceCount() == 1 else 's'}"
    return text


def short_id(event) -> str:
    """Stateless short id: the start time in hex plus a hash of EventKit's long identifier.

    EventKit's own identifier is about 75 characters and shared by all occurrences of a series.
    """
    start = int(event.startDate().timeIntervalSince1970())
    return f"{start:x}{sha1(event.eventIdentifier().encode()).hexdigest()[:4]}"


def describe_event(event) -> dict:
    relative = [a for a in event.alarms() or [] if a.absoluteDate() is None]
    status = {EventKit.EKEventStatusTentative: "tentative", EventKit.EKEventStatusCanceled: "cancelled"}
    return {
        "id": short_id(event),
        "title": event.title(),
        "day": to_datetime(event.startDate()).strftime("%a"),
        "start": to_iso(event.startDate(), event.isAllDay()),
        "end": to_iso(event.endDate(), event.isAllDay()),
        "calendar": calendar_name(event.calendar(), EVENTS),
        "location": event.location(),
        "notes": event.notes(),
        "url": event.URL().absoluteString() if event.URL() else None,
        "alerts": sorted(round(-a.relativeOffset() / 60) for a in relative),
        "repeats": describe_repeat(event),
        "attendees": [
            f"{a.name() or a.URL().resourceSpecifier()} ({PARTICIPATION[a.participantStatus()]})"
            for a in event.attendees() or []
        ],
        "status": status.get(event.status()),
    }


def describe_reminder(reminder) -> dict:
    priority = priority_name(reminder.priority())
    return {
        "id": reminder.calendarItemIdentifier(),
        "title": reminder.title(),
        "list": calendar_name(reminder.calendar(), REMINDERS),
        "due": from_components(reminder.dueDateComponents()),
        "notes": reminder.notes(),
        "priority": None if priority == "none" else priority,
        "repeats": describe_repeat(reminder),
        "completed_at": to_iso(reminder.completionDate()) if reminder.completionDate() else None,
    }


def summarize_event(event, span: Span) -> str:
    start = to_datetime(event.startDate())
    when = start.strftime("%a %d %b %Y" if event.isAllDay() else "%a %d %b %Y, %H:%M")
    text = f"{event.title() or 'Untitled'}, {when} ({calendar_name(event.calendar(), EVENTS)})"
    return f"{text}, {SPAN_TEXT[span]}" if event.hasRecurrenceRules() else text


def summarize_reminder(reminder) -> str:
    due = from_components(reminder.dueDateComponents())
    text = f"{reminder.title() or 'Untitled'} ({calendar_name(reminder.calendar(), REMINDERS)})"
    return f"{text}, due {due.replace('T', ' ')}" if due else text


def fetch_events(begin: datetime, end: datetime, calendars=None) -> list:
    predicate = store.predicateForEventsWithStartDate_endDate_calendars_(to_nsdate(begin), to_nsdate(end), calendars)
    return sorted(store.eventsMatchingPredicate_(predicate) or [], key=lambda e: e.startDate().timeIntervalSince1970())


def find_event(event_id: str, span: Span = "this"):
    try:
        start = datetime.fromtimestamp(int(event_id[:-4], 16))
        nearby = fetch_events(start - timedelta(seconds=1), start + timedelta(seconds=1))
    except (ValueError, OverflowError, OSError):
        nearby = []
    event = next((e for e in nearby if short_id(e) == event_id), None)
    if event is None:
        raise ToolError(
            f"No event with id '{event_id}'. Ids change when an event is edited; list_events has current ones."
        )
    if span == "all" and event.hasRecurrenceRules():
        event = store.eventWithIdentifier_(event.eventIdentifier()) or event
    return event


def find_events(event_ids: list[str], span: Span) -> list:
    """Resolve ids to events, once each even if several ids name the same series."""
    return list({short_id(event): event for event in (find_event(i, span) for i in event_ids)}.values())


def find_reminder(reminder_id: str):
    reminder = store.calendarItemWithIdentifier_(reminder_id)
    if reminder is None or not reminder.isKindOfClass_(EventKit.EKReminder):
        raise ToolError(f"No reminder with id '{reminder_id}'. Get current ids from list_reminders.")
    return reminder


def set_times(event, start: str | None, end: str | None):
    """Apply start and end. Without an end the event keeps its length, or gets an hour (a day if all-day)."""
    if start and end and is_date_only(start) != is_date_only(end):
        raise ToolError("Give start and end both as dates or both as datetimes.")
    old_start, was_all_day = event.startDate(), event.isAllDay()
    length = event.endDate().timeIntervalSinceDate_(old_start) if old_start else None
    if start:
        event.setAllDay_(is_date_only(start))
        event.setStartDate_(to_nsdate(parse_date(start)))
    if end:
        event.setEndDate_(to_nsdate(parse_date(end)))
    elif start:
        if length is None or was_all_day != event.isAllDay():
            length = 0 if event.isAllDay() else 3600
        event.setEndDate_(event.startDate().dateByAddingTimeInterval_(length))
    if event.endDate().timeIntervalSinceDate_(event.startDate()) < 0:
        raise ToolError("The event ends before it starts.")


def set_alerts(item, minutes: list[int] | None):
    if minutes is not None:
        item.setAlarms_([EventKit.EKAlarm.alarmWithRelativeOffset_(-60 * m) for m in minutes] or None)


def set_due(reminder, due: str):
    """Set or clear the due date. A time also sets a notification."""
    for alarm in list(reminder.alarms() or []):
        if alarm.absoluteDate() is not None:
            reminder.removeAlarm_(alarm)
    reminder.setDueDateComponents_(to_components(due) if due else None)
    if due and not is_date_only(due):
        reminder.addAlarm_(EventKit.EKAlarm.alarmWithAbsoluteDate_(to_nsdate(parse_date(due))))


def check(item, ok, error):
    """Raise EventKit's error and drop the unsaved changes so later reads don't see them."""
    if not ok:
        item.reset()
        raise ToolError(error.localizedDescription() if error else "EventKit refused the change.")


def save_event(event, span: Span = "this"):
    future = EventKit.EKSpanThisEvent if span == "this" else EventKit.EKSpanFutureEvents
    check(event, *store.saveEvent_span_commit_error_(event, future, True, None))


def save_reminder(reminder):
    check(reminder, *store.saveReminder_commit_error_(reminder, True, None))


def confirm(ctx: Context, what: str, lines: list[str], code: str | None) -> Elicit[Confirmation] | Confirmation:
    """Ask the user before deleting: in a dialog, or through the chat if the client has no dialogs.

    Without a dialog the first call deletes nothing and returns the question with a code. The code is a hash
    of the question, so a second call only deletes what the user was asked about.
    """
    count = f"this {what}" if len(lines) == 1 else f"these {len(lines)} {what}s"
    question = f"Permanently delete {count}?\n\n" + "\n".join(f"• {line}" for line in lines)
    capability = ctx.client_capabilities.elicitation if ctx.client_capabilities else None
    if capability is not None and (capability.form is not None or capability.url is None):
        return Elicit(question, Confirmation)
    expected = sha1(question.encode()).hexdigest()[:6]
    if code != expected:
        raise ToolError(
            "Nothing was deleted yet. This app cannot show a confirmation dialog, so ask the user in chat:\n\n"
            f"{question}\n\n"
            f"If they agree, call again with the same arguments and confirm_code '{expected}'."
        )
    return Confirmation()


def confirm_events(
    event_ids: list[str], span: Span, confirm_code: str | None, ctx: Context
) -> Elicit[Confirmation] | Confirmation:
    ensure_access(EVENTS)
    return confirm(ctx, "event", [summarize_event(e, span) for e in find_events(event_ids, span)], confirm_code)


def confirm_reminders(
    reminder_ids: list[str], confirm_code: str | None, ctx: Context
) -> Elicit[Confirmation] | Confirmation:
    ensure_access(REMINDERS)
    lines = [summarize_reminder(find_reminder(i)) for i in dict.fromkeys(reminder_ids)]
    return confirm(ctx, "reminder", lines, confirm_code)


def count_events(calendar) -> int:
    """Events in the calendar from four years back to four years ahead (EventKit's longest query span).

    A recurring series counts once, not once per occurrence.
    """
    now = datetime.now()
    window = timedelta(days=1460)
    found = {
        e.eventIdentifier() for begin in (now - window, now) for e in fetch_events(begin, begin + window, [calendar])
    }
    return len(found)


def confirm_calendar(calendar: str, confirm_code: str | None, ctx: Context) -> Elicit[Confirmation] | Confirmation:
    ensure_access(EVENTS)
    target = find_calendar(calendar, EVENTS)
    if target.isImmutable():
        raise ToolError(f"'{calendar_name(target, EVENTS)}' is managed by the system and cannot be deleted.")
    count = count_events(target)
    contents = "no events" if count == 0 else f"{count} event{'s' if count != 1 else ''} that will be deleted with it"
    line = f"{target.title()} ({target.source().title()}), {contents} (counted 4 years back and ahead)"
    return confirm(ctx, "calendar", [line], confirm_code)


def require_confirmed(answer) -> None:
    if answer.action != "accept" or not answer.data.delete:
        raise ToolError("The user declined the deletion. Nothing was deleted.")


@tool(title="List calendars", annotations=READ_ONLY)
def list_calendars() -> str:
    """List all event calendars."""
    ensure_access(EVENTS)
    return describe_calendars(EVENTS, store.defaultCalendarForNewEvents())


@tool(title="List events", annotations=READ_ONLY)
def list_events(
    start: Annotated[str | None, Field(description="Start of the range. Defaults to now.")] = None,
    days: Annotated[int, Field(ge=1, le=1460, description="Length of the range in days.")] = 7,
    calendar: Annotated[str | None, Field(description="Only events from this calendar.")] = None,
    query: Query = None,
) -> str:
    """List or search events in a time range, sorted by start. Recurring events appear once per occurrence."""
    ensure_access(EVENTS)
    begin = parse_local(start)
    calendars = [find_calendar(calendar, EVENTS)] if calendar else None
    events = fetch_events(begin, begin + timedelta(days=days), calendars)
    return dumps([describe_event(e) for e in events if matches(query, e)])


@tool(title="Find free time", annotations=READ_ONLY)
def find_free_time(
    start: Annotated[str | None, Field(description="Start of the range. Defaults to now.")] = None,
    days: Annotated[int, Field(ge=1, le=60, description="Length of the range in days.")] = 7,
    min_minutes: Annotated[int, Field(ge=5, description="Shortest slot worth returning.")] = 30,
    day_start: Annotated[str, Field(description="Earliest time of day, HH:MM.")] = "09:00",
    day_end: Annotated[str, Field(description="Latest time of day, HH:MM.")] = "18:00",
    weekends: Annotated[bool, Field(description="Include Saturday and Sunday.")] = False,
) -> str:
    """Find free slots between events across all calendars.

    All-day events, cancelled events and events marked as free do not block time.
    """
    ensure_access(EVENTS)
    try:
        opens, closes = time.fromisoformat(day_start), time.fromisoformat(day_end)
    except ValueError:
        raise ToolError("Give day_start and day_end as HH:MM, e.g. 09:00.") from None
    begin = parse_local(start)
    finish = begin + timedelta(days=days)
    busy = [
        (e.startDate().timeIntervalSince1970(), e.endDate().timeIntervalSince1970())
        for e in fetch_events(begin, finish)
        if not e.isAllDay()
        and e.availability() != EventKit.EKEventAvailabilityFree
        and e.status() != EventKit.EKEventStatusCanceled
    ]
    slots = []
    for offset in range(days + 1):
        day = begin.date() + timedelta(days=offset)
        if day.weekday() >= 5 and not weekends:
            continue
        cursor = max(datetime.combine(day, opens), begin).timestamp()
        close = min(datetime.combine(day, closes), finish).timestamp()
        for busy_start, busy_end in [*busy, (close, close)]:
            free_until = min(busy_start, close)
            if free_until - cursor >= min_minutes * 60:
                slots.append(
                    {
                        "day": day.strftime("%a"),
                        "start": datetime.fromtimestamp(cursor).isoformat(timespec="minutes"),
                        "end": datetime.fromtimestamp(free_until).isoformat(timespec="minutes"),
                        "minutes": int((free_until - cursor) // 60),
                    }
                )
            cursor = max(cursor, busy_end)
    return dumps(slots)


@tool(title="Create event", annotations=CREATE)
def create_event(
    title: str,
    start: Annotated[str, Field(description="Start, e.g. 2026-10-17T16:30. A date without time is all-day.")],
    end: Annotated[
        str | None,
        Field(description="End. For all-day events the last day. Defaults to one hour, or the same day."),
    ] = None,
    calendar: Annotated[str | None, Field(description="Calendar title. Defaults to the default calendar.")] = None,
    location: Annotated[str | None, Field(description="Address or place name.")] = None,
    notes: Notes = None,
    url: Annotated[str | None, Field(description="Link, e.g. to a video call.")] = None,
    alerts: Alerts = None,
    repeat: Repeat = None,
    repeat_interval: RepeatInterval = 1,
    repeat_days: RepeatDays = None,
    repeat_until: RepeatUntil = None,
    repeat_count: RepeatCount = None,
) -> str:
    """Create a calendar event, optionally recurring."""
    ensure_access(EVENTS)
    event = EventKit.EKEvent.eventWithEventStore_(store)
    event.setTitle_(title)
    set_times(event, start, end)
    event.setLocation_(location)
    event.setNotes_(notes)
    event.setURL_(NSURL.URLWithString_(url) if url else None)
    event.setCalendar_(find_calendar(calendar, EVENTS) if calendar else store.defaultCalendarForNewEvents())
    set_alerts(event, alerts)
    if repeat:
        event.addRecurrenceRule_(recurrence_rule(repeat, repeat_interval, repeat_days, repeat_until, repeat_count))
    save_event(event)
    return dumps(describe_event(event))


@tool(title="Update event", annotations=UPDATE)
def update_event(
    event_id: Annotated[str, Field(description="Id from list_events.")],
    title: str | None = None,
    start: Annotated[str | None, Field(description="New start. Without a new end the event keeps its length.")] = None,
    end: Annotated[str | None, Field(description="New end. For all-day events the last day.")] = None,
    calendar: Annotated[str | None, Field(description="Move the event to this calendar.")] = None,
    location: Annotated[str | None, Field(description="New location. An empty string clears it.")] = None,
    notes: Annotated[str | None, Field(description="New notes. An empty string clears them.")] = None,
    url: Annotated[str | None, Field(description="New link. An empty string clears it.")] = None,
    alerts: Annotated[Alerts, Field(description="Replaces all alerts. An empty list clears them.")] = None,
    span: EventSpan = "this",
) -> str:
    """Change an event. Only the given fields change; this overwrites their old values."""
    ensure_access(EVENTS)
    event = find_event(event_id, span)
    if title is not None:
        event.setTitle_(title)
    set_times(event, start, end)
    if calendar:
        event.setCalendar_(find_calendar(calendar, EVENTS))
    if location is not None:
        event.setLocation_(location or None)
    if notes is not None:
        event.setNotes_(notes or None)
    if url is not None:
        event.setURL_(NSURL.URLWithString_(url) if url else None)
    set_alerts(event, alerts)
    save_event(event, span)
    return dumps(describe_event(event))


@tool(title="Delete events", annotations=DELETE)
def delete_events(
    event_ids: Annotated[list[str], Field(min_length=1, max_length=50, description="Ids from list_events.")],
    confirmation: Annotated[ElicitationResult[Confirmation], Resolve(confirm_events)],
    span: EventSpan = "this",
    confirm_code: ConfirmCode = None,
) -> str:
    """Permanently delete events. The user is shown what will be deleted and confirms it first."""
    require_confirmed(confirmation)
    events = find_events(event_ids, span)
    future = EventKit.EKSpanThisEvent if span == "this" else EventKit.EKSpanFutureEvents
    deleted = []
    for event in events:
        summary = summarize_event(event, span)
        check(event, *store.removeEvent_span_commit_error_(event, future, True, None))
        deleted.append(summary)
    return f"Deleted: {'; '.join(deleted)}."


@tool(title="Delete calendar", annotations=DELETE)
def delete_calendar(
    calendar: Annotated[str, Field(description="Calendar title from list_calendars.")],
    confirmation: Annotated[ElicitationResult[Confirmation], Resolve(confirm_calendar)],
    confirm_code: ConfirmCode = None,
) -> str:
    """Permanently delete an event calendar and every event in it. The user is shown the calendar and how many
    events it holds and confirms it first. To keep its events, move them with update_event before deleting."""
    require_confirmed(confirmation)
    target = find_calendar(calendar, EVENTS)
    title = calendar_name(target, EVENTS)
    ok, error = store.removeCalendar_commit_error_(target, True, None)
    if not ok:
        raise ToolError(error.localizedDescription() if error else "EventKit refused to delete the calendar.")
    return f"Deleted calendar: {title}."


@tool(title="List reminder lists", annotations=READ_ONLY)
def list_reminder_lists() -> str:
    """List all reminder lists."""
    ensure_access(REMINDERS)
    return describe_calendars(REMINDERS, store.defaultCalendarForNewReminders())


@tool(title="List reminders", annotations=READ_ONLY)
def list_reminders(
    list_name: Annotated[str | None, Field(description="Only reminders from this list.")] = None,
    due_before: Annotated[str | None, Field(description="Only open reminders due before this date.")] = None,
    completed_since: Annotated[
        str | None,
        Field(description="Return the reminders completed since this date instead of the open ones."),
    ] = None,
    query: Query = None,
) -> str:
    """List open reminders sorted by due date, or recently completed ones, newest first."""
    ensure_access(REMINDERS)
    lists = [find_calendar(list_name, REMINDERS)] if list_name else None
    if completed_since:
        predicate = store.predicateForCompletedRemindersWithCompletionDateStarting_ending_calendars_(
            to_nsdate(parse_date(completed_since)), None, lists
        )
    else:
        predicate = store.predicateForIncompleteRemindersWithDueDateStarting_ending_calendars_(
            None, to_nsdate(parse_date(due_before)) if due_before else None, lists
        )
    (reminders,) = wait_for(store.fetchRemindersMatchingPredicate_completion_, predicate)
    result = [describe_reminder(r) for r in reminders or [] if matches(query, r)]
    if completed_since:
        return dumps(sorted(result, key=lambda r: r["completed_at"], reverse=True))
    return dumps(sorted(result, key=lambda r: (r["due"] is None, r["due"] or "")))


@tool(title="Create reminder", annotations=CREATE)
def create_reminder(
    title: str,
    due: Annotated[
        str | None,
        Field(description="Due date (2026-10-17) or datetime (2026-10-17T21:00). A time adds a notification."),
    ] = None,
    list_name: Annotated[str | None, Field(description="List title. Defaults to the default list.")] = None,
    notes: Notes = None,
    priority: Priority = "none",
    repeat: Repeat = None,
    repeat_interval: RepeatInterval = 1,
    repeat_days: RepeatDays = None,
    repeat_until: RepeatUntil = None,
    repeat_count: RepeatCount = None,
) -> str:
    """Create a reminder, optionally recurring. Recurring reminders need a due date."""
    ensure_access(REMINDERS)
    if repeat and not due:
        raise ToolError("Recurring reminders need a due date.")
    reminder = EventKit.EKReminder.reminderWithEventStore_(store)
    reminder.setTitle_(title)
    reminder.setNotes_(notes)
    reminder.setPriority_(PRIORITIES[priority])
    reminder.setCalendar_(find_calendar(list_name, REMINDERS) if list_name else store.defaultCalendarForNewReminders())
    if due:
        set_due(reminder, due)
    if repeat:
        reminder.addRecurrenceRule_(recurrence_rule(repeat, repeat_interval, repeat_days, repeat_until, repeat_count))
    save_reminder(reminder)
    return dumps(describe_reminder(reminder))


@tool(title="Update reminder", annotations=UPDATE)
def update_reminder(
    reminder_id: Annotated[str, Field(description="Id from list_reminders.")],
    title: str | None = None,
    completed: Annotated[bool | None, Field(description="True marks it done, false reopens it.")] = None,
    due: Annotated[str | None, Field(description="New due date or datetime. An empty string clears it.")] = None,
    list_name: Annotated[str | None, Field(description="Move the reminder to this list.")] = None,
    notes: Annotated[str | None, Field(description="New notes. An empty string clears them.")] = None,
    priority: Priority | None = None,
) -> str:
    """Change a reminder or mark it done. Only the given fields change; this overwrites their old values."""
    ensure_access(REMINDERS)
    reminder = find_reminder(reminder_id)
    if title is not None:
        reminder.setTitle_(title)
    if completed is not None:
        reminder.setCompleted_(completed)
    if due is not None:
        set_due(reminder, due)
    if list_name:
        reminder.setCalendar_(find_calendar(list_name, REMINDERS))
    if notes is not None:
        reminder.setNotes_(notes or None)
    if priority is not None:
        reminder.setPriority_(PRIORITIES[priority])
    save_reminder(reminder)
    return dumps(describe_reminder(reminder))


@tool(title="Delete reminders", annotations=DELETE)
def delete_reminders(
    reminder_ids: Annotated[list[str], Field(min_length=1, max_length=50, description="Ids from list_reminders.")],
    confirmation: Annotated[ElicitationResult[Confirmation], Resolve(confirm_reminders)],
    confirm_code: ConfirmCode = None,
) -> str:
    """Permanently delete reminders. The user is shown what will be deleted and confirms it first.

    To tick a reminder off, use update_reminder with completed instead.
    """
    require_confirmed(confirmation)
    deleted = []
    for reminder in [find_reminder(i) for i in dict.fromkeys(reminder_ids)]:
        summary = summarize_reminder(reminder)
        check(reminder, *store.removeReminder_commit_error_(reminder, True, None))
        deleted.append(summary)
    return f"Deleted: {'; '.join(deleted)}."


mcp = MCPServer(
    "apple-calendar",
    title="Calendar MCP",
    version=version("calendar-mcp"),
    instructions=(
        "Apple Calendar events and Reminders on this Mac. "
        f"Times are local wall time ({NSTimeZone.localTimeZone().name()}) in ISO-8601, e.g. 2026-10-17T16:30; "
        "a date without a time means all-day. "
        "Calendar and list names come from list_calendars and list_reminder_lists. "
        "Change or delete items by the id that the list and create tools return; "
        "an event id names one occurrence and can change when the event is edited, "
        "so use the id the last call returned. "
        "Deleting is permanent and the user confirms it first, so call the delete tools directly without "
        "asking in chat: they show a dialog, or return what to ask the user where the app has no dialogs."
    ),
    tools=TOOLS,
)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
