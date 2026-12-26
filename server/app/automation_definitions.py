"""Shared automation validation contracts, independent of either execution runtime."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from temporalio.client import ScheduleCalendarSpec, ScheduleRange, ScheduleSpec

from .automation_sources import EventTrigger

# One exact product connection grant. Grant IDs are derived from the selected
# account, so authoring never names a provider type.
CONNECTION_ID = r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
MAX_CONNECTIONS = 30

# Bound for one preview request. Leap-day cron expressions need at most four
# years to produce an occurrence.
PREVIEW_YEARS = 8
CRON_LIMITS = {
    'minute': (0, 59), 'hour': (0, 23), 'day_of_month': (1, 31),
    'month': (1, 12), 'day_of_week': (0, 7),
}


@dataclass(frozen=True)
class Occurrence:
    """One matching instant, rendered in UTC and in the schedule's zone."""

    at: datetime
    local: datetime
    offset_seconds: int
    dst: Literal['normal', 'fold_first', 'fold_second'] = 'normal'


@dataclass(frozen=True)
class ScheduleGap:
    """A matching wall-clock time that a forward transition removed."""

    local: datetime
    reason: Literal['dst_gap'] = 'dst_gap'


def _cron_values(text: str, low: int, high: int, *, weekday: bool) -> set[int]:
    """One cron field, using Temporal's range rules (including Sunday = 7)."""
    match = re.fullmatch(r'(\*|\d+(?:-\d+)?)(?:/(\d+))?', text)
    if match is None:
        raise ValueError('Use numeric cron fields with *, lists, ranges, or / steps.')
    value, step_text = match.groups()
    step = int(step_text or 1)
    if not 1 <= step <= high - low + 1:
        raise ValueError('Cron contains an out-of-range value.')
    if value == '*':
        start, end = low, high
    elif '-' in value:
        start, end = (int(number) for number in value.split('-'))
    else:
        start, end = int(value), high if step_text else int(value)
    if start < low or start > high or end < start or end > high:
        raise ValueError('Cron contains an out-of-range value.')
    if weekday and end == 7:
        # Temporal folds Sunday 7 onto 0. A step that includes 7 also matches 0.
        if (7 - start) % step == 0 and (step > 1 or start > 1):
            if start == 7:
                return {0}
            end = 6
            return {0} | set(range(start, end + 1, step))
        end = 6
    return set(range(start, end + 1, step))


def cron_fields(expression: str) -> dict[str, set[int]]:
    """Parse a five-field cron expression into Temporal-compatible value sets."""
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError('Use five cron fields: minute hour day month weekday.')
    parsed = {}
    for (name, (low, high)), text in zip(CRON_LIMITS.items(), fields):
        values: set[int] = set()
        for part in text.split(','):
            values |= _cron_values(part, low, high, weekday=name == 'day_of_week')
        parsed[name] = values
    return parsed


class SelfManagement(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    instructions: bool = False
    schedule: bool = False

    def allowed(self):
        return [key for key, value in self.model_dump().items() if value]


class Timing(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    frequency: Literal['hourly', 'daily', 'weekdays', 'weekly', 'cron', 'once'] = 'weekdays'
    time: str = Field(default='09:00', pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    weekday: int = Field(default=1, ge=0, le=6)  # Sunday = 0, as in Temporal.
    timezone: str = Field(default='America/Los_Angeles', max_length=100)
    cron: str = Field(default='', max_length=200)
    run_at: datetime | None = None

    @model_validator(mode='after')
    def valid_schedule(self):
        if self.frequency == 'once':
            if not self.run_at or self.run_at.utcoffset() is None:
                raise ValueError('Choose a one-time date with its timezone.')
            self.run_at = self.run_at.astimezone(UTC).replace(microsecond=0)
        if self.frequency == 'cron':
            cron_fields(self.cron)
        return self

    @field_validator('timezone')
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('Choose a valid IANA timezone, such as America/Los_Angeles.') from None
        return value

    def _field_sets(self) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
        """Month, day-of-month, day-of-week, hour and minute sets behind `spec()`."""
        if self.frequency == 'cron':
            fields = cron_fields(self.cron)
            return (
                fields['month'], fields['day_of_month'], {value % 7 for value in fields['day_of_week']},
                fields['hour'], fields['minute'],
            )
        hour, minute = map(int, self.time.split(':'))
        days = {1, 2, 3, 4, 5} if self.frequency == 'weekdays' else {self.weekday} if self.frequency == 'weekly' else {0, 1, 2, 3, 4, 5, 6}
        hours = set(range(24)) if self.frequency == 'hourly' else {hour}
        return set(range(1, 13)), set(range(1, 32)), days, hours, {minute}

    def occurrences(self, after: datetime, limit: int) -> tuple[list[Occurrence], list[ScheduleGap]]:
        """Preview matching instants after `after`, mirroring Temporal's schedule spec.

        Temporal evaluates calendar fields in the selected zone against absolute
        time: a repeated wall-clock hour matches both copies, and a wall-clock
        time removed by a forward transition is skipped. `once` is a single UTC
        instant because `spec()` stores it as a UTC calendar.
        """
        if limit < 1:
            raise ValueError('Preview at least one occurrence.')
        if after.tzinfo is None:
            raise ValueError('Preview requires an aware reference time.')
        after = after.astimezone(UTC)
        zone = ZoneInfo(self.timezone)
        if self.frequency == 'once':
            assert self.run_at is not None
            local = self.run_at.astimezone(zone)
            return ([Occurrence(self.run_at, local, _offset(local))] if self.run_at > after else []), []
        months, days, weekdays, hours, minutes = self._field_sets()
        found: list[Occurrence] = []
        gaps: list[ScheduleGap] = []
        day = after.astimezone(zone).date()
        local_after = after.astimezone(zone).replace(tzinfo=None)
        for _ in range(366 * PREVIEW_YEARS):
            if len(found) >= limit:
                break
            if day.month in months and day.day in days and (day.weekday() + 1) % 7 in weekdays:
                candidates: list[Occurrence] = []
                for hour in sorted(hours):
                    for minute in sorted(minutes):
                        wall = datetime.combine(day, time(hour, minute))
                        resolved = _resolve(wall, zone)
                        if resolved is None:
                            if wall > local_after:
                                gaps.append(ScheduleGap(wall))
                        else:
                            candidates.extend(item for item in resolved if item.at > after)
                candidates.sort(key=lambda item: item.at)
                found.extend(candidates)
            day += timedelta(days=1)
        found.sort(key=lambda item: item.at)
        return found[:limit], gaps[:limit]

    def spec(self):
        if self.frequency == 'cron':
            return ScheduleSpec(cron_expressions=[self.cron], time_zone_name=self.timezone)
        if self.frequency == 'once':
            at = self.run_at
            return ScheduleSpec(time_zone_name='UTC', calendars=[ScheduleCalendarSpec(
                year=[ScheduleRange(at.year)], month=[ScheduleRange(at.month)], day_of_month=[ScheduleRange(at.day)],
                hour=[ScheduleRange(at.hour)], minute=[ScheduleRange(at.minute)], second=[ScheduleRange(at.second)])])
        hour, minute = map(int, self.time.split(':'))
        days = [ScheduleRange(1, 5)] if self.frequency == 'weekdays' else [ScheduleRange(self.weekday)] if self.frequency == 'weekly' else [ScheduleRange(0, 6)]
        return ScheduleSpec(time_zone_name=self.timezone, calendars=[ScheduleCalendarSpec(
            hour=[ScheduleRange(0, 23)] if self.frequency == 'hourly' else [ScheduleRange(hour)],
            minute=[ScheduleRange(minute)], day_of_week=days)])


def _offset(value: datetime) -> int:
    offset = value.utcoffset()
    assert offset is not None and value.tzinfo is not None
    return int(offset.total_seconds())


def _resolve(wall: datetime, zone: ZoneInfo) -> list[Occurrence] | None:
    """Map one wall time to Temporal's matching instants; `None` is a DST gap."""
    first = wall.replace(tzinfo=zone, fold=0)
    second = wall.replace(tzinfo=zone, fold=1)
    if first.utcoffset() == second.utcoffset():
        return [Occurrence(first.astimezone(UTC), first, _offset(first))]
    if first.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != wall:
        return None
    return [
        Occurrence(first.astimezone(UTC), first, _offset(first), 'fold_first'),
        Occurrence(second.astimezone(UTC), second, _offset(second), 'fold_second'),
    ]


class Trigger(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    id: str = Field(default_factory=lambda: uuid4().hex, pattern=r'^[A-Za-z0-9_-]{1,40}$')
    schedule: Timing | None = None
    event: EventTrigger | None = None

    @model_validator(mode='after')
    def one_source(self):
        if bool(self.schedule) == bool(self.event):
            raise ValueError('Each trigger must have one schedule or one event source.')
        return self


class Definition(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=100)
    prompt: str = Field(min_length=3)
    session_id: str | None = Field(
        default=None, pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$',
        description='Continue this existing shared chat on every run, retaining its history and computer. Omit for a new chat each run.',
    )
    triggers: list[Trigger] = Field(min_length=1)
    max_runs_per_hour: int | None = Field(default=50, ge=1)
    queue_events: bool = False
    overlap: Literal['allow_all', 'skip', 'queue'] = Field(
        default='allow_all',
        description='What a new occurrence does while this automation still has an active run. '
                    'allow_all starts it immediately; skip records the occurrence without a run; '
                    'queue keeps one bounded schedule tick and retries inside the catch-up window, '
                    'or leaves an event waiting in its inbox.',
    )
    metadata: dict[Annotated[str, Field(min_length=1)], str] = Field(default_factory=dict)
    self_management: SelfManagement = Field(default_factory=SelfManagement,
        description='Owner-authorized changes this automation and its workers may make to its own instructions or existing schedules. Enable only when the owner requests this. Other definition fields remain fixed.')
    repo_url: str = Field(default='', max_length=500)
    github_repository_id: int | None = Field(default=None, gt=0, strict=True)
    environment_id: str = Field(default='auto', pattern=r'^(auto|none|[0-9a-f]{32})$',
                                description='Reusable project environment id from automation_environments. Each run pins its active validated build. auto matches the repository, or the workspace default when no repository is set; none uses base tools.')
    connection_ids: list[Annotated[str, Field(pattern=CONNECTION_ID)]] = Field(
        default_factory=list, max_length=MAX_CONNECTIONS,
        description='Exact product connection accounts this automation may use, chosen in Connections. '
                    'A later enrollment, rename or revocation never changes this selection; '
                    'an account that changed requires explicit reselection.',
    )
    model: str = Field(default='', max_length=120)
    # Missing on old saved definitions: preserve their original runtime.
    harness: str = Field(default='hermes', min_length=1, max_length=80)
    mode: Literal['modal', 'demo'] = 'modal'

    @model_validator(mode='before')
    @classmethod
    def upgrade_single_trigger(cls, value):
        if not isinstance(value, dict):
            return value
        data = dict(value)
        timing, event = data.pop('timing', None), data.pop('event', None)
        if 'triggers' not in data:
            if event:
                event = dict(event)
                if 'max_runs_per_hour' in event:
                    data.setdefault('max_runs_per_hour', event.pop('max_runs_per_hour'))
                data['triggers'] = [{'id': 'default', 'event': event}]
            else:
                data['triggers'] = [{'id': 'default', 'schedule': timing or {}}]
        sources = [t.model_dump() if isinstance(t, BaseModel) else t for t in data['triggers']] if isinstance(data['triggers'], list) else []
        events = [t.get('event') for t in sources if isinstance(t, dict)]
        events = [e.model_dump() if isinstance(e, BaseModel) else e for e in events]
        if 'max_runs_per_hour' not in data and any(e.get('provider') == 'slack' and e.get('event') == 'message.posted' for e in events if isinstance(e, dict)):
            data['max_runs_per_hour'] = 150
        return data

    @model_validator(mode='after')
    def distinct_triggers(self):
        if len({t.id for t in self.triggers}) != len(self.triggers):
            raise ValueError('Each trigger needs a unique identifier.')
        webhooks = [t.event for t in self.triggers if t.event and t.event.provider == 'webhook']
        if len(webhooks) > 1 and any(t.webhook_mapping is not None for t in webhooks):
            raise ValueError('A mapped webhook must be the only generic webhook on its receiver.')
        if any(t.webhook_connector is not None for t in webhooks):
            first = webhooks[0]
            if any(
                t.webhook_connector != first.webhook_connector or t.webhook_auth != first.webhook_auth
                for t in webhooks[1:]
            ):
                raise ValueError('All triggers on one webhook receiver must share one connector and authentication.')
        return self

    @field_validator('repo_url')
    @classmethod
    def repository(cls, value):
        value = value.removesuffix('/')
        if value and not re.fullmatch(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', value):
            raise ValueError('Use a https://github.com/owner/repository URL.')
        return value


class Save(BaseModel):
    model_config = ConfigDict(extra='forbid')
    definition: Definition
    revision: int = Field(default=0, ge=0)


class Toggle(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=1)
    paused: bool


class Launch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=1)
    client_id: str = Field(pattern=r'^[A-Za-z0-9_-]{8,80}$')


class Claim(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    item_key: str = Field(min_length=1, max_length=160, pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:/-]*$')


# Original Temporal schedule synchronization receipt, retained for drain checks.
SCHEDULE_VERSION = 1
