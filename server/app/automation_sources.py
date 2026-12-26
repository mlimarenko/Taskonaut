"""Provider event vocabularies, scoped filters, and complete attributed agent context."""
import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from markdown_it import MarkdownIt
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator
from pydantic_core import SchemaValidator, core_schema

from .event_values import items, obj, scalar, text
from .integrations import events as integration_events

EVENT_CHOICES = {
    'session': [('message.posted','New session message')],
    'slack': [('message.posted','New message'), ('reaction.added','Reaction added')],
    'github': [('issues','Issue'), ('issue_comment','Issue comment'), ('pull_request','Pull request'),
               ('pull_request_review','PR review'), ('pull_request_review_comment','PR review comment'),
               ('check_run','CI check completed'), ('push','Push')],
    'gitlab': [('merge_request','Merge request'), ('note.merge_request','MR comment'), ('issue','Issue'),
               ('note.issue','Issue comment'), ('push','Push'), ('pipeline','Pipeline')],
    'linear': [('issue.created','Issue created'), ('issue.labeled','Label added'), ('issue.status_changed','Status changed'),
               ('issue.priority_changed','Priority changed'), ('issue.assigned','Assigned'), ('issue.moved','Moved to team')],
    'youtrack': [('issue.created','Issue created'), ('comment.created','Comment created')],
    'planfix': [('task.ready','Ready task')],
    'jira': [('issue.created','Issue created'), ('issue.updated','Issue updated'), ('issue.labeled','Label added'),
             ('issue.status_changed','Status changed'), ('issue.assigned','Assigned'),
             ('comment.created','Comment created'), ('comment.updated','Comment edited')],
    'pylon': [('issue.created','Issue created'), ('issue.tag_added','Tag added'), ('issue.status_changed','Status changed')],
    'pagerduty': [('incident.triggered','Incident triggered'), ('incident.acknowledged','Acknowledged'),
                  ('incident.resolved','Resolved'), ('incident.updated','Updated')],
    'webhook': [],
}
# Every key normalize() can return. A durable external wait may project only
# these keys into the graph, so authoring cannot invent an event field.
CONTEXT_KEYS = frozenset({
    'provider', 'event', 'action', 'item', 'title', 'body', 'url', 'status',
    'conclusion', 'branch', 'session_id', 'message_id', 'user_id', 'conversation',
    'context_truncated', 'repository_id', 'repository', 'sha', 'channel',
    'message_ts', 'user', 'mr_id', 'iid', 'note_id', 'mention',
    'resource_type', 'resource_id', 'actor', 'text_fields', 'mentions',
    'labels', 'state', 'ref', 'target_branch', 'paths',
})
# These events restrict deliveries to a default action when none is configured.
GITHUB_DEFAULT_ACTIONS = {
    'issue_comment': 'created',
    'pull_request_review': 'submitted',
    'pull_request_review_comment': 'created',
}
IDENTIFIER = r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$'
UUID = r'^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
PLANFIX_ACCOUNT = r'^https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.planfix\.com/rest$'
PLANFIX_NUMBER = r'^[1-9][0-9]{0,18}$'
PLANFIX_TASK_EVENT = 'task.ready'
MAX_PLANFIX_NUMBER = 2**63 - 1
JsonPath = Annotated[tuple[Annotated[str, Field(min_length=1, max_length=128)], ...],
                     Field(min_length=1, max_length=8)]
InputName = Annotated[str, Field(pattern=r'^[A-Za-z][A-Za-z0-9_]{0,63}$')]
_SCALAR_TYPES = {"string": str, "integer": int, "boolean": bool}
MENTION_HANDLE_PATTERN = r'@[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?'
_HEADER_NAME_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$'
DEFAULT_MENTION_FIELDS: tuple[str, ...] = ('title', 'description', 'comment', 'body', 'note', 'text')
_MENTION_MARKDOWN = MarkdownIt('commonmark').disable('text_join')
_MENTION_FIND_RE = re.compile(r'(?<![\w.@/+\-\\])(' + MENTION_HANDLE_PATTERN + r')(?![\w@/+-]|\.[\w.-])')


def _validate_regex(pattern: str) -> str:
    """Validate a pattern using Pydantic's linear-time Rust regex engine."""
    if not pattern:
        return ''
    try:
        SchemaValidator(core_schema.str_schema(pattern=pattern))
    except Exception:
        raise ValueError('Use a valid regular expression without lookarounds or backreferences.') from None
    return pattern


def _inline_mentions(children, found: list[str], seen: set[str]) -> None:
    links = 0
    for child in children or ():
        if child.type == 'link_open':
            links += 1
        elif child.type == 'link_close':
            links -= 1
        elif child.type == 'text' and links == 0:
            for match in _MENTION_FIND_RE.finditer(child.content):
                handle = match.group(1).casefold()
                if handle not in seen:
                    seen.add(handle)
                    found.append(handle)


def extract_mentions(content: object) -> tuple[str, ...]:
    """Extract literal Markdown @handles, skipping code, blockquotes, links and escapes."""
    raw = text(content)
    if '@' not in raw:
        return ()
    found: list[str] = []
    seen: set[str] = set()
    quotes = 0
    for token in _MENTION_MARKDOWN.parse(raw):
        if token.type == 'blockquote_open':
            quotes += 1
        elif token.type == 'blockquote_close':
            quotes -= 1
        elif token.type == 'inline' and quotes == 0:
            _inline_mentions(token.children, found, seen)
    return tuple(found)


def contains_mention(content: object, mention: str) -> bool:
    """Return True if a literal Markdown @handle appears outside excluded contexts."""
    if not mention:
        return False
    return mention.casefold() in extract_mentions(content)


def extract_event_mentions(
    text_fields: Mapping[str, str], fields: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Extract unique lowercased @handles from the requested text fields."""
    keys = fields if fields is not None else tuple(text_fields.keys())
    found: list[str] = []
    seen: set[str] = set()
    for key in keys:
        value = text_fields.get(key)
        if not value:
            continue
        for handle in extract_mentions(value):
            if handle not in seen:
                seen.add(handle)
                found.append(handle)
    return tuple(found)


class EventActor(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    username: str = ''
    id: str = ''
    is_bot: bool = False
    is_system: bool = False


class EventRef(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    branch: str = ''
    target_branch: str = ''
    sha: str = ''
    paths: tuple[str, ...] = ()


class NormalizedEvent(BaseModel):
    """Provider-agnostic event representation evaluated by universal TriggerFilters."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    provider: str
    event_type: str
    action: str = ''
    resource_type: str = ''
    resource_id: str = ''
    url: str = ''
    actor: EventActor = Field(default_factory=EventActor)
    text_fields: dict[str, str] = Field(default_factory=dict)
    mentions: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    state: str = ''
    conclusion: str = ''
    ref: EventRef = Field(default_factory=EventRef)
    payload: dict[str, Any] = Field(default_factory=dict)

    def to_context(
        self,
        *,
        title: str | None = None,
        body: str | None = None,
        matched_mention: str = '',
        extra: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        resolved_title = self.text_fields.get('title', '') if title is None else title
        if body is None:
            resolved_body = next(
                (self.text_fields[k] for k in ('comment', 'note', 'body', 'description', 'text')
                 if self.text_fields.get(k)),
                '',
            )
        else:
            resolved_body = body
        context: dict[str, object] = {
            'provider': self.provider,
            'event': self.event_type,
            'action': self.action,
            'item': self.resource_id,
            'title': resolved_title,
            'body': resolved_body,
            'url': self.url,
            'status': self.state,
            'conclusion': self.conclusion,
            'branch': self.ref.branch,
            'sha': self.ref.sha,
            'resource_type': self.resource_type,
            'resource_id': self.resource_id,
            'actor': self.actor.model_dump(mode='json'),
            'text_fields': dict(self.text_fields),
            'mentions': list(self.mentions),
            'labels': list(self.labels),
            'state': self.state,
            'ref': self.ref.model_dump(mode='json'),
            'target_branch': self.ref.target_branch,
            'paths': list(self.ref.paths),
        }
        if matched_mention:
            context['mention'] = matched_mention
        if extra:
            context.update(extra)
        return context


class TriggerFilters(BaseModel):
    """Universal provider-agnostic event filters evaluated on NormalizedEvent."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid', str_strip_whitespace=True)
    event_types: tuple[Annotated[str, Field(min_length=1, max_length=80)], ...] = Field(default=(), max_length=32)
    mention_handles: tuple[Annotated[str, Field(min_length=2, max_length=255)], ...] = Field(default=(), max_length=32)
    mention_fields: tuple[Annotated[str, Field(min_length=1, max_length=64)], ...] = Field(
        default=DEFAULT_MENTION_FIELDS, max_length=16,
    )
    allow_self_mention: bool = False
    labels_any: tuple[Annotated[str, Field(min_length=1, max_length=100)], ...] = Field(default=(), max_length=64)
    labels_all: tuple[Annotated[str, Field(min_length=1, max_length=100)], ...] = Field(default=(), max_length=64)
    states: tuple[Annotated[str, Field(min_length=1, max_length=100)], ...] = Field(default=(), max_length=32)
    exclude_authors: tuple[Annotated[str, Field(min_length=1, max_length=255)], ...] = Field(default=(), max_length=64)
    sender_type: Literal['any', 'human', 'bot'] = 'any'
    branches: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = Field(default=(), max_length=32)
    target_branches: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = Field(
        default=(), max_length=32, exclude_if=lambda value: not value,
    )
    path_globs: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = Field(default=(), max_length=64)
    regex_match: str = Field(default='', max_length=500)

    @model_validator(mode='after')
    def valid_filter_values(self):
        for handle in self.mention_handles:
            if not re.fullmatch(MENTION_HANDLE_PATTERN, handle):
                raise ValueError('Mention handles must use valid @handle format.')
        if self.regex_match:
            _validate_regex(self.regex_match)
        return self


class WebhookAuthConfig(BaseModel):
    """Configurable authentication for incoming webhooks."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid', str_strip_whitespace=True)
    mode: Literal['auto', 'bearer', 'hmac_sha256', 'taskonaut_hmac'] = 'auto'
    signature_header: str = Field(default='', max_length=128)
    signature_prefix: str = Field(default='', max_length=64)
    event_header: str = Field(default='', max_length=128)

    @model_validator(mode='after')
    def valid_headers(self):
        if self.signature_header and not re.fullmatch(_HEADER_NAME_PATTERN, self.signature_header):
            raise ValueError('Use a valid HTTP header name for the webhook signature.')
        if self.event_header and not re.fullmatch(_HEADER_NAME_PATTERN, self.event_header):
            raise ValueError('Use a valid HTTP header name for the event header.')
        if self.mode == 'hmac_sha256' and not self.signature_header:
            raise ValueError('Specify signature_header when using hmac_sha256 webhook authentication.')
        return self


def _parse_envelope_path(value: Any) -> Any:
    if value is None or value == '':
        return None
    if isinstance(value, str):
        parts = tuple(part.strip() for part in value.split('.'))
        if not parts or any(not part for part in parts):
            raise ValueError('Envelope dot paths must contain non-empty segments.')
        return parts
    if isinstance(value, list):
        return tuple(value)
    return value


EnvelopePath = Annotated[JsonPath | None, BeforeValidator(_parse_envelope_path)]


def _extract_string_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, list):
        out: list[str] = []
        for entry in value:
            if isinstance(entry, str) and entry:
                out.append(entry)
            elif isinstance(entry, dict):
                name = text(entry.get('name') or entry.get('title') or entry.get('label'))
                if name:
                    out.append(name)
        return tuple(out)
    return ()


class WebhookEnvelopeMapping(BaseModel):
    """Dot-path or tuple-path extraction from arbitrary JSON payloads into NormalizedEvent."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    event_type: EnvelopePath = None
    action: EnvelopePath = None
    resource_type: EnvelopePath = None
    resource_id: EnvelopePath = None
    url: EnvelopePath = None
    actor_username: EnvelopePath = None
    actor_id: EnvelopePath = None
    actor_is_bot: EnvelopePath = None
    actor_is_system: EnvelopePath = None
    title: EnvelopePath = None
    description: EnvelopePath = None
    comment: EnvelopePath = None
    body: EnvelopePath = None
    text_fields: dict[str, JsonPath] = Field(default_factory=dict, max_length=16)
    labels: EnvelopePath = None
    state: EnvelopePath = None
    conclusion: EnvelopePath = None
    branch: EnvelopePath = None
    target_branch: EnvelopePath = None
    sha: EnvelopePath = None
    paths: EnvelopePath = None

    @model_validator(mode='before')
    @classmethod
    def coerce_text_field_paths(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get('text_fields'), dict):
            normalized = {}
            for key, value in data['text_fields'].items():
                parsed = _parse_envelope_path(value)
                if parsed is None:
                    raise ValueError(f'text_fields.{key} must be a non-empty path.')
                normalized[key] = parsed
            return {**data, 'text_fields': normalized}
        return data

    def extract(
        self, payload: Mapping[str, Any], *, provider: str = 'webhook', default_event: str = '*',
    ) -> NormalizedEvent:
        def str_at(path: JsonPath | None) -> str:
            if path is None:
                return ''
            value = _at_path(payload, path)
            return scalar(value) if value is not None else ''

        def bool_at(path: JsonPath | None) -> bool:
            if path is None:
                return False
            return bool(_at_path(payload, path))

        extracted_text: dict[str, str] = {}
        for name, path in (('title', self.title), ('description', self.description),
                           ('comment', self.comment), ('body', self.body)):
            value = str_at(path)
            if value:
                extracted_text[name] = value
        for name, path in self.text_fields.items():
            value = str_at(path)
            if value:
                extracted_text[name] = value
        branch = str_at(self.branch).removeprefix('refs/heads/')
        target_branch = str_at(self.target_branch).removeprefix('refs/heads/')
        labels = _extract_string_list(_at_path(payload, self.labels)) if self.labels else ()
        paths = _extract_string_list(_at_path(payload, self.paths)) if self.paths else ()
        event_type = str_at(self.event_type) or default_event
        return NormalizedEvent(
            provider=provider,
            event_type=event_type,
            action=str_at(self.action),
            resource_type=str_at(self.resource_type),
            resource_id=str_at(self.resource_id),
            url=str_at(self.url),
            actor=EventActor(
                username=str_at(self.actor_username),
                id=str_at(self.actor_id),
                is_bot=bool_at(self.actor_is_bot),
                is_system=bool_at(self.actor_is_system),
            ),
            text_fields=extracted_text,
            mentions=extract_event_mentions(extracted_text),
            labels=labels,
            state=str_at(self.state),
            conclusion=str_at(self.conclusion),
            ref=EventRef(branch=branch, target_branch=target_branch, sha=str_at(self.sha), paths=paths),
            payload=dict(payload),
        )


ConditionValue = (
    Annotated[str, Field(strict=True, max_length=256)]
    | Annotated[int, Field(strict=True, ge=-(2**53 - 1), le=2**53 - 1)]
    | Annotated[bool, Field(strict=True)]
)


class WebhookCondition(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: JsonPath
    one_of: tuple[ConditionValue, ...] = Field(min_length=1, max_length=32)

    def __eq__(self, other: object) -> bool:
        # Published graph entries compare triggers by value. JSON true must not authorize 1.
        return isinstance(other, WebhookCondition) and self.model_dump_json() == other.model_dump_json()

    def matches(self, payload: Mapping[str, Any]) -> bool:
        value = _at_path(payload, self.path)
        return any(type(value) is type(candidate) and value == candidate for candidate in self.one_of)


class WebhookEvent(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    id: str = Field(pattern=r'^[A-Za-z][A-Za-z0-9._-]{0,79}$')
    label: str = Field(min_length=1, max_length=100)
    where: tuple[WebhookCondition, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode='after')
    def distinct_paths(self):
        paths = {condition.path for condition in self.where}
        if len(paths) != len(self.where) or any(path[:i] in paths for path in paths for i in range(1, len(path))):
            raise ValueError('Each condition needs a distinct scalar path. Use one_of for alternatives.')
        return self

    def example(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for condition in self.where:
            target = payload
            for part in condition.path[:-1]:
                target = target.setdefault(part, {})
            target[condition.path[-1]] = condition.one_of[0]
        return payload


class WebhookConnector(BaseModel):
    """Portable event catalogue. Authentication belongs to the receiver, never the description."""

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    envelope: WebhookEnvelopeMapping
    events: tuple[WebhookEvent, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode='after')
    def valid_catalogue(self):
        if len({event.id for event in self.events}) != len(self.events):
            raise ValueError('Connector event IDs must be unique.')
        if self.envelope.event_type is not None:
            raise ValueError('Connector events are identified by their conditions, not envelope.event_type.')
        if len(self.model_dump_json().encode()) > 32768:
            raise ValueError('A webhook connector cannot exceed 32 KiB.')
        return self

    def select(self, event_id: str) -> WebhookEvent:
        for event in self.events:
            if event.id == event_id:
                return event
        raise ValueError('Select an event declared by the webhook connector.')

    def extract(self, event_id: str, payload: Mapping[str, Any]) -> NormalizedEvent | None:
        if not all(condition.matches(payload) for condition in self.select(event_id).where):
            return None
        event = self.envelope.extract(payload, default_event=event_id)
        # Only the declared projection may reach the workflow or its text filters.
        return event.model_copy(update={'payload': {}})


def _match_branch(pattern: str, branch: str) -> bool:
    if any(ch in pattern for ch in '*?['):
        return fnmatch.fnmatchcase(branch, pattern)
    return branch == pattern


def _match_path_glob(pattern: str, path: str) -> bool:
    clean_path = path.lstrip('/').removeprefix('./')
    clean_pattern = pattern.lstrip('/').removeprefix('./')
    if '**' not in clean_pattern:
        return fnmatch.fnmatchcase(clean_path, clean_pattern)
    try:
        if PurePosixPath(clean_path).match(clean_pattern):
            return True
    except ValueError:
        pass
    # Handle leading/nested **/ segments matching zero or more directories.
    regex_parts: list[str] = []
    i = 0
    while i < len(clean_pattern):
        if clean_pattern[i:i + 3] == '**/':
            regex_parts.append('(?:.*/)?')
            i += 3
        elif clean_pattern[i:i + 2] == '**':
            regex_parts.append('.*')
            i += 2
        elif clean_pattern[i] == '*':
            regex_parts.append('[^/]*')
            i += 1
        elif clean_pattern[i] == '?':
            regex_parts.append('[^/]')
            i += 1
        else:
            regex_parts.append(re.escape(clean_pattern[i]))
            i += 1
    return re.fullmatch(''.join(regex_parts), clean_path) is not None


def _matched_mention(event: NormalizedEvent, filters: TriggerFilters) -> tuple[bool, str]:
    """Return (passed, matched_handle) for mention_handles."""
    if not filters.mention_handles:
        return True, ''
    if event.text_fields:
        candidates = extract_event_mentions(event.text_fields, filters.mention_fields)
    else:
        candidates = tuple(handle.casefold() for handle in event.mentions)
    candidate_set = set(candidates)
    author_handle = ('@' + event.actor.username.lstrip('@').casefold()) if event.actor.username else ''
    for target in filters.mention_handles:
        folded = target.casefold()
        if folded not in candidate_set:
            continue
        if not filters.allow_self_mention and author_handle and author_handle == folded:
            continue
        return True, folded
    return False, ''


def evaluate_filters(event: NormalizedEvent, filters: TriggerFilters) -> bool:
    """Evaluate universal TriggerFilters against a NormalizedEvent for any provider."""
    if filters.event_types and event.event_type not in filters.event_types:
        return False
    if filters.sender_type == 'human' and (event.actor.is_bot or event.actor.is_system):
        return False
    if filters.sender_type == 'bot' and not event.actor.is_bot:
        return False
    if filters.exclude_authors:
        excluded = {author.lstrip('@').casefold() for author in filters.exclude_authors}
        if event.actor.username and event.actor.username.lstrip('@').casefold() in excluded:
            return False
        if event.actor.id and event.actor.id.casefold() in excluded:
            return False
    if filters.states:
        allowed_states = {state.casefold() for state in filters.states}
        if event.state.casefold() not in allowed_states:
            return False
    if filters.labels_any or filters.labels_all:
        event_labels = {label.casefold() for label in event.labels}
        if filters.labels_any and not (event_labels & {label.casefold() for label in filters.labels_any}):
            return False
        if filters.labels_all and not ({label.casefold() for label in filters.labels_all} <= event_labels):
            return False
    if filters.branches and not any(_match_branch(pattern, event.ref.branch) for pattern in filters.branches):
        return False
    if filters.target_branches and (
        not event.ref.target_branch
        or not any(_match_branch(pattern, event.ref.target_branch) for pattern in filters.target_branches)
    ):
        return False
    if filters.path_globs:
        if not event.ref.paths or not any(
            _match_path_glob(glob, path)
            for glob in filters.path_globs
            for path in event.ref.paths
        ):
            return False
    mention_ok, _ = _matched_mention(event, filters)
    if not mention_ok:
        return False
    if filters.regex_match:
        haystack = '\n'.join(value for value in event.text_fields.values() if value)
        if not haystack and event.payload:
            haystack = json.dumps(event.payload, ensure_ascii=False)
        try:
            SchemaValidator(core_schema.str_schema(pattern=filters.regex_match)).validate_python(haystack)
        except Exception:
            return False
    return True


def compile_trigger_filters(t: EventTrigger) -> TriggerFilters:
    """Compile legacy flat trigger fields and optional TriggerFilters into one evaluator model."""
    base = t.filters
    mention_handles = list(base.mention_handles) if base else []
    mention_fields = base.mention_fields if base else DEFAULT_MENTION_FIELDS
    if t.mention:
        folded = {h.casefold() for h in mention_handles}
        if t.mention.casefold() not in folded:
            mention_handles.append(t.mention)
        # Preserve MR comment semantics when only the legacy mention field is used.
        if base is None and t.provider == 'gitlab' and t.event == 'note.merge_request':
            mention_fields = ('note', 'comment', 'body')
    sender_type = base.sender_type if base and base.sender_type != 'any' else t.sender_type
    if t.mention and t.sender_type == 'any' and (base is None or base.sender_type == 'any'):
        sender_type = 'human'
    return TriggerFilters(
        event_types=base.event_types if base else (),
        mention_handles=tuple(mention_handles),
        mention_fields=mention_fields,
        allow_self_mention=base.allow_self_mention if base else False,
        labels_any=base.labels_any if base else (),
        labels_all=base.labels_all if base else (),
        states=base.states if base else (),
        exclude_authors=base.exclude_authors if base else (),
        sender_type=sender_type,
        branches=base.branches if base else (),
        target_branches=base.target_branches if base else (),
        path_globs=base.path_globs if base else (),
        regex_match=base.regex_match if base else '',
    )


class WebhookInput(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    name: InputName
    path: JsonPath
    type: Literal['string', 'integer', 'boolean']


class WebhookMapping(BaseModel):
    """Map JSON properties to named graph inputs, without running expressions."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid')
    event_path: JsonPath = ('event',)
    resource_path: JsonPath
    version_path: JsonPath
    inputs: tuple[WebhookInput, ...] = Field(min_length=1, max_length=32)
    success_status: Literal[200, 202] = 202

    @model_validator(mode='after')
    def valid_paths(self):
        names = {binding.name for binding in self.inputs}
        if len(names) != len(self.inputs):
            raise ValueError('Webhook input names must be distinct.')
        if names & {'prompt', 'graph_outputs'}:
            raise ValueError('Webhook mappings cannot replace reserved graph inputs.')
        identity = {self.event_path, self.resource_path, self.version_path}
        if len(identity) != 3:
            raise ValueError('Webhook event, resource and version must use distinct paths.')
        paths = {binding.path: binding.type for binding in self.inputs}
        if any(binding.type != paths[binding.path] for binding in self.inputs):
            raise ValueError('Mappings of the same path must use the same type.')
        if (self.event_path in paths and paths[self.event_path] != 'string'
                or any(paths.get(path) == 'boolean' for path in (self.resource_path, self.version_path))):
            raise ValueError('Input type conflicts with its webhook event, resource or version path.')
        all_paths = identity | paths.keys()
        if any(path[:i] in all_paths for path in all_paths for i in range(1, len(path))):
            raise ValueError('A webhook path cannot be both an input value and its parent object.')
        return self


class InvalidWebhookInput(ValueError):
    """An authenticated webhook matched the event but did not satisfy its mapping."""


PLANFIX_MAPPING = WebhookMapping(
    event_path=('event',),
    resource_path=('task_id',),
    version_path=('transition_id',),
    inputs=(
        WebhookInput(name='account', path=('account',), type='string'),
        WebhookInput(name='project_id', path=('project_id',), type='integer'),
        WebhookInput(name='task_id', path=('task_id',), type='integer'),
        WebhookInput(name='transition_id', path=('transition_id',), type='string'),
    ),
)
# The owner-configured Planfix outgoing script must send this fixed body with the
# existing Taskonaut x-taskonaut-* HMAC headers. The exact outbound header/body
# serialization and the stable transition variable remain unverified until a real
# tenant is available. This slice reads only; it does not write comments or task
# status, and Planfix task-status POST documents no expected status or revision.


def _at_path(payload, path):
    value = payload
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _webhook_identity(value):
    if type(value) is str and value and len(value) <= 200 and not any(ord(c) < 32 or ord(c) == 127 for c in value):
        return value
    if type(value) is int and value.bit_length() <= 256:
        return value
    raise InvalidWebhookInput('Webhook resource and version must be bounded strings or integers.')


def _mapped_webhook(trigger, payload):
    mapping = trigger.webhook_mapping
    if _at_path(payload, mapping.event_path) != trigger.event:
        return None
    resource = _webhook_identity(_at_path(payload, mapping.resource_path))
    version = _webhook_identity(_at_path(payload, mapping.version_path))
    inputs = {}
    for binding in mapping.inputs:
        value = _at_path(payload, binding.path)
        if type(value) is not _SCALAR_TYPES[binding.type] or (
            type(value) is str and len(value) > 65536 or type(value) is int and value.bit_length() > 256
        ):
            raise InvalidWebhookInput(f'Webhook input {binding.name} must be a bounded {binding.type}.')
        inputs[binding.name] = value
    return {'event': trigger.event, 'resource': resource, 'version': version, 'inputs': inputs}


class EventTrigger(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True, extra='forbid', str_strip_whitespace=True)
    provider: Literal['session','slack','github','gitlab','planfix','linear','jira','pylon','pagerduty','youtrack','webhook']
    session_id: str = Field(default='', max_length=36)
    event: str = Field(default='*', min_length=1, max_length=80)
    repository: str = Field(default='', max_length=200)
    repository_id: int | None = Field(default=None, gt=0, strict=True)
    team_id: str = Field(default='', max_length=36)
    assignee_id: str = Field(default='', max_length=128)
    label_id: str = Field(default='', max_length=36)
    label: str = Field(default='', max_length=100)
    channel_id: str = Field(default='', max_length=32)
    text_contains: str = Field(default='', max_length=200)
    text_starts_with: str = Field(default='', max_length=200)
    mention: str = Field(default='', max_length=255, exclude_if=lambda value: not value)
    reaction: str = Field(default='', max_length=100)
    include_thread_replies: bool = False
    sender_type: Literal['any','human','bot'] = 'any'
    action: str = Field(default='', max_length=80)
    status: str = Field(default='', max_length=100)
    priority: int | None = Field(default=None, ge=0, le=4)
    conclusion: str = Field(default='', max_length=60)
    branch: str = Field(default='', max_length=200)
    project: str = Field(default='', max_length=100)
    epic: str = Field(default='', max_length=100)
    service_id: str = Field(default='', max_length=100)
    urgency: str = Field(default='', max_length=30)
    account: str = Field(default='', max_length=2048, exclude_if=lambda value: not value)
    payload_pattern: str = Field(default='', max_length=500)
    webhook_mapping: WebhookMapping | None = Field(default=None, exclude_if=lambda value: value is None)
    filters: TriggerFilters | None = Field(default=None, exclude_if=lambda value: value is None)
    webhook_auth: WebhookAuthConfig | None = Field(default=None, exclude_if=lambda value: value is None)
    webhook_envelope: WebhookEnvelopeMapping | None = Field(default=None, exclude_if=lambda value: value is None)
    webhook_connector: WebhookConnector | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode='after')
    def valid_filters(self):
        if self.webhook_connector is not None:
            allowed = {'provider', 'event', 'webhook_connector', 'webhook_auth', 'filters', 'sender_type'}
            if self.provider != 'webhook' or _has_provider_filters(self, allowed):
                raise ValueError('A custom connector requires a webhook with no other mapping or payload pattern.')
            self.webhook_connector.select(self.event)
        if self.provider != 'planfix' and self.account:
            raise ValueError('A Planfix account is only valid for Planfix sources.')
        if self.provider == 'planfix':
            _validate_planfix_filters(self)
        elif self.webhook_mapping is not None:
            _validate_mapped_webhook_filters(self)
        _validate_session_filters(self)
        _validate_event_choice(self)
        integration_events.validate_trigger(self)
        if self.provider == 'linear':
            _validate_linear_filters(self)
        if self.provider == 'slack':
            _validate_slack_filters(self)
        if self.payload_pattern:
            _validate_regex(self.payload_pattern)
        return self


def _has_provider_filters(t: EventTrigger, allowed: set[str]) -> bool:
    return any(
        getattr(t, name) != field.default
        for name, field in type(t).model_fields.items() if name not in allowed
    )


def _validate_planfix_filters(t: EventTrigger) -> None:
    allowed = {'provider', 'event', 'account', 'project', 'webhook_mapping'}
    if t.event != PLANFIX_TASK_EVENT:
        raise ValueError('Planfix sources support only the ready-task event.')
    if not re.fullmatch(PLANFIX_ACCOUNT, t.account):
        raise ValueError('Enter the exact HTTPS Planfix account REST root ending in /rest.')
    if not re.fullmatch(PLANFIX_NUMBER, t.project):
        raise ValueError('Choose the exact numeric Planfix project.')
    if _has_provider_filters(t, allowed):
        raise ValueError('Planfix ready-task sources support only an exact account and numeric project.')
    if t.webhook_mapping is not None and t.webhook_mapping != PLANFIX_MAPPING:
        raise ValueError('Planfix ready-task sources use the fixed task template.')
    t.webhook_mapping = PLANFIX_MAPPING


def _validate_mapped_webhook_filters(t: EventTrigger) -> None:
    allowed = {'provider', 'event', 'webhook_mapping', 'webhook_auth', 'webhook_envelope', 'filters'}
    if t.provider != 'webhook' or t.event == '*' or _has_provider_filters(t, allowed):
        raise ValueError('A mapped webhook needs an exact event and cannot use provider filters.')


def _validate_session_filters(t: EventTrigger) -> None:
    if t.session_id and (t.provider != 'session' or not re.fullmatch(
        r'(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})', t.session_id
    )):
        raise ValueError('Session filters require a session source and an exact product session ID.')
    if t.provider == 'session':
        allowed = {'provider', 'event', 'session_id', 'text_contains', 'text_starts_with', 'sender_type', 'mention', 'filters'}
        if t.sender_type == 'bot' or _has_provider_filters(t, allowed):
            raise ValueError('Session messages support only session ID and text filters, from human senders.')


def _validate_event_choice(t: EventTrigger) -> None:
    supported = dict(EVENT_CHOICES[t.provider])
    legacy_github = t.provider == 'github' and t.event.split('.')[0] in supported
    if t.provider != 'webhook' and t.event not in supported and not legacy_github:
        raise ValueError('Choose a supported event for this integration.')
    if t.provider == 'github' and t.repository_id is None and not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+', t.repository):
        raise ValueError('Choose an exact repository or GitLab project path.')


def _validate_linear_filters(t: EventTrigger) -> None:
    if not re.fullmatch(UUID, t.team_id):
        raise ValueError('A Linear team ID is required.')
    for value in (t.assignee_id, t.label_id):
        if value and not re.fullmatch(UUID, value):
            raise ValueError('Linear user and label IDs must be UUIDs.')


def _validate_slack_filters(t: EventTrigger) -> None:
    if t.channel_id and not re.fullmatch(r'[CG][A-Z0-9]{7,30}', t.channel_id):
        raise ValueError('Choose a Slack channel ID (C… or G…).')
    if t.event == 'reaction.added' and not t.reaction:
        raise ValueError('Choose a reaction name, such as rotating_light.')
    if t.event == 'reaction.added' and (t.text_contains or t.text_starts_with or t.sender_type == 'bot'):
        raise ValueError('Reaction events support channel and emoji filters, not message text or bot filters.')
    if not t.channel_id and not any((t.text_contains, t.text_starts_with, t.reaction, t.sender_type != 'any')):
        raise ValueError('Across-channel Slack triggers need a message, reaction, or sender filter.')


def _github_action(trigger: EventTrigger, *, fallback: str = '') -> str:
    """Resolve explicit and legacy actions before applying event defaults."""
    kind, _, legacy_action = trigger.event.partition('.')
    return trigger.action or legacy_action or GITHUB_DEFAULT_ACTIONS.get(kind, fallback)


def planfix_event_matches_account(payload, endpoint: str) -> bool:
    return bool(endpoint) and text(obj(payload).get('account')) == endpoint


def _planfix_number(value) -> bool:
    return type(value) is int and 1 <= value <= MAX_PLANFIX_NUMBER


def _planfix_context(t, mapped):
    """Project only the allowlisted typed ready-task identity; payload prose is not authority."""
    inputs = mapped.get('inputs')
    if not isinstance(inputs, dict):
        return None
    account, project_id = inputs.get('account'), inputs.get('project_id')
    task_id, transition_id = inputs.get('task_id'), inputs.get('transition_id')
    if account != t.account or type(project_id) is not int or str(project_id) != t.project:
        return None
    if not _planfix_number(project_id) or not _planfix_number(task_id):
        return None
    if not isinstance(transition_id, str) or not re.fullmatch(IDENTIFIER, transition_id):
        return None
    return {
        'provider': 'planfix', 'event': t.event, 'action': '',
        'item': f'{project_id}:{task_id}', 'title': 'Planfix ready task', 'body': '',
        'url': '', 'status': '', 'conclusion': '', 'branch': '',
        'inputs': {
            'account': account, 'project_id': project_id,
            'task_id': task_id, 'transition_id': transition_id,
        },
    }


@dataclass(kw_only=True)
class _EventFields:
    event: str
    action: str = ''
    title: object = ''
    body: object = ''
    url: object = ''
    item: object = ''
    branch: str = ''
    status: str = ''
    conclusion: str = ''
    bot: bool = False
    extra: dict[str, object] = field(default_factory=dict)


def _normalize_mapped(t, p):
    mapped = _mapped_webhook(t, p)
    if mapped is None:
        return None
    if t.provider == 'planfix':
        return _planfix_context(t, mapped)
    result: dict[str, object] = {'provider': 'webhook', **mapped}
    if t.webhook_envelope is not None or t.filters is not None or t.mention:
        env = (
            t.webhook_envelope.extract(p, provider='webhook', default_event=t.event)
            if t.webhook_envelope is not None
            else _default_webhook_event(t, p, p)
        )
        compiled = compile_trigger_filters(t)
        mention_ok, matched = _matched_mention(env, compiled)
        if not mention_ok or not evaluate_filters(env, compiled):
            return None
        if t.webhook_envelope is not None:
            result = {**env.to_context(matched_mention=matched), **result}
        elif matched:
            result['mention'] = matched
    return result


def _normalize_session(t, p):
    if t.session_id and p.get('session_id') != t.session_id:
        return None
    event = text(p.get('event'))
    title, body, url = 'Session message', p.get('body'), p.get('url')
    item = scalar(p.get('session_id')) + ':' + scalar(p.get('message_id'))
    extra = {'session_id':text(p.get('session_id')), 'message_id':p.get('message_id'),
             'user_id':text(p.get('user_id')),
             'conversation':[{**{key:obj(m)[key] for key in ('id','user_id','created_at','input_kind','source','response_to_id') if key in obj(m)},
                              'role':text(obj(m).get('role')), 'content':text(obj(m).get('content'))}
                             for m in items(p.get('conversation'))],
             'context_truncated':bool(p.get('context_truncated'))}
    return _EventFields(event=event, title=title, body=body, url=url, item=item, extra=extra)


def _github_missing_target(event, issue, pr):
    return (event in {'issues','issue_comment'} and not issue
            or event in {'pull_request','pull_request_review','pull_request_review_comment'} and not pr)


def _github_label_matches(t, p, data, action):
    if not t.label:
        return True
    labels = [obj(x).get('name') for x in items(data.get('labels'))]
    if action == 'labeled':
        return text(obj(p.get('label')).get('name')) == t.label
    return t.label in labels


def _github_repository(t, p):
    if t.repository_id is None:
        return None
    repository = obj(p.get('repository'))
    if type(repository.get('id')) is not int or repository['id'] != t.repository_id:
        return None
    return repository


def _github_target(t, p, event, action):
    issue, pr = obj(p.get('issue')), obj(p.get('pull_request'))
    data = issue if event in {'issues','issue_comment'} else pr
    if _github_missing_target(event, issue, pr):
        return None
    if event == 'issues' and issue.get('pull_request'):
        return None
    if event in GITHUB_DEFAULT_ACTIONS and action != _github_action(t):
        return None
    return pr, data


def _github_check_run(action, event, data, detail):
    if event != 'check_run':
        return data, '', ''
    if action != 'completed':
        return None
    return detail, text(detail.get('status')), text(detail.get('conclusion'))


def _github_payload_fields(t, p, data, detail, pr, repository):
    branch = text(p.get('ref') or obj(pr.get('head')).get('ref') or obj(data.get('check_suite')).get('head_branch')).removeprefix('refs/heads/')
    target_branch = text(obj(pr.get('base')).get('ref')).removeprefix('refs/heads/')
    title = data.get('title') or data.get('name') or ('Push to ' + branch)
    body = detail.get('body') or data.get('body') or obj(p.get('head_commit')).get('message') or obj(data.get('output')).get('summary')
    url = detail.get('html_url') or data.get('html_url') or data.get('details_url') or p.get('compare')
    item = str(t.repository_id) + ':' + scalar(data.get('number') or data.get('id') or p.get('after'))
    text_fields: dict[str, str] = {}
    if text(title):
        text_fields['title'] = text(title)
    description = text(data.get('body'))
    if description:
        text_fields['description'] = description
    comment_body = text(detail.get('body') or obj(p.get('head_commit')).get('message') or obj(data.get('output')).get('summary'))
    if comment_body:
        text_fields['comment'] = comment_body
    if text(body):
        text_fields['body'] = text(body)
    labels = [name for name in (text(obj(x).get('name')) for x in items(data.get('labels'))) if name]
    if text(obj(p.get('label')).get('name')) and text(obj(p.get('label')).get('name')) not in labels:
        labels.append(text(obj(p.get('label')).get('name')))
    paths: list[str] = []
    for commit in items(p.get('commits')):
        entry = obj(commit)
        for key in ('added', 'modified', 'removed'):
            for path in items(entry.get(key)):
                if isinstance(path, str) and path and path not in paths:
                    paths.append(path)
    extra: dict[str, object] = {
        'repository_id': t.repository_id,
        'repository': text(repository.get('full_name')),
        'sha': text(data.get('head_sha') or p.get('after')),
        'text_fields': text_fields,
        'labels': labels,
        'state': text(data.get('state') or detail.get('status')),
        'target_branch': target_branch,
        'paths': paths,
    }
    return branch, title, body, url, item, extra


def _normalize_github(t, p, event_header):
    repository = _github_repository(t, p)
    if repository is None:
        return None
    action, event = text(p.get('action')), event_header
    bot = obj(p.get('sender')).get('type') == 'Bot'
    target = _github_target(t, p, event, action)
    if target is None:
        return None
    pr, data = target
    detail = obj(p.get('comment') or p.get('review') or p.get('check_run'))
    check = _github_check_run(action, event, data, detail)
    if check is None:
        return None
    data, status, conclusion = check
    if not _github_label_matches(t, p, data, action):
        return None
    branch, title, body, url, item, extra = _github_payload_fields(t, p, data, detail, pr, repository)
    if '.' in t.event:
        event += '.' + action
    return _EventFields(event=event, action=action, title=title, body=body, url=url, item=item,
                        branch=branch, status=status, conclusion=conclusion, bot=bot, extra=extra)


def _normalize_gitlab(t, p):
    context = integration_events.gitlab_context(t, p)
    if context is None:
        return None
    event, action, title, body, url, item, status, branch, bot, extra = context
    return _EventFields(event=event, action=action, title=title, body=body, url=url, item=item,
                        status=status, branch=branch, bot=bot, extra=extra)


def _linear_added_labels(data, previous):
    current = {x for x in items(data.get('labelIds')) if isinstance(x, str)}
    before = {x for x in items(previous.get('labelIds')) if isinstance(x, str)}
    return current - before


def _linear_event(t, p, data, previous):
    if p.get('action') == 'create':
        return 'issue.created'
    if p.get('action') != 'update':
        return ''
    changes = {'issue.status_changed':'stateId','issue.priority_changed':'priority','issue.assigned':'assigneeId','issue.moved':'teamId'}
    field = changes.get(t.event)
    if field and field in previous and previous[field] != data.get(field) and (field != 'assigneeId' or data.get(field)):
        return t.event
    if t.event == 'issue.labeled':
        added = _linear_added_labels(data, previous)
        if 'labelIds' in previous and added and (not t.label_id or t.label_id in added):
            return t.event
    return ''


def _normalize_linear(t, p):
    data, previous = obj(p.get('data')), obj(p.get('updatedFrom'))
    if p.get('type') != 'Issue' or (data.get('teamId') or obj(data.get('team')).get('id')) != t.team_id:
        return None
    if t.assignee_id and (data.get('assigneeId') or obj(data.get('assignee')).get('id')) != t.assignee_id:
        return None
    if t.label_id and t.label_id not in items(data.get('labelIds')):
        return None
    if t.priority is not None and data.get('priority') != t.priority:
        return None
    status = text(data.get('stateId') or obj(data.get('state')).get('id'))
    event = _linear_event(t, p, data, previous)
    text_fields: dict[str, str] = {}
    if text(data.get('title')):
        text_fields['title'] = text(data.get('title'))
    if text(data.get('description')):
        text_fields['description'] = text(data.get('description'))
        text_fields['body'] = text(data.get('description'))
    labels = [x for x in items(data.get('labelIds')) if isinstance(x, str)]
    for entry in items(data.get('labels')):
        name = text(obj(entry).get('name'))
        if name and name not in labels:
            labels.append(name)
    actor_raw = obj(p.get('actor') or data.get('creator'))
    extra: dict[str, object] = {'text_fields': text_fields, 'labels': labels, 'state': status}
    if actor_raw:
        extra['actor'] = EventActor(
            username=text(actor_raw.get('name') or actor_raw.get('email')),
            id=scalar(actor_raw.get('id')),
            is_bot=actor_raw.get('type') == 'bot',
        ).model_dump(mode='json')
    return _EventFields(event=event, status=status, title=data.get('title'), body=data.get('description'),
                        url=p.get('url'), item=data.get('identifier') or data.get('id'), extra=extra)


def _normalize_youtrack(t, p):
    context = integration_events.youtrack_context(t, p)
    if context is None:
        return None
    event, title, body, url, item, extra = context
    return _EventFields(event=event, title=title, body=body, url=url, item=item, extra=extra)


def _jira_change_matches(t, entry):
    field = entry.get('field')
    if t.event == 'issue.labeled' and field == 'labels':
        added = set(text(entry.get('toString')).split()) - set(text(entry.get('fromString')).split())
        return bool(added and (not t.label or t.label in added))
    if (t.event, field) in {('issue.status_changed','status'),('issue.assigned','assignee')}:
        return field != 'assignee' or bool(entry.get('to'))
    return False


def _jira_event(t, hook, change):
    mapping = {'jira:issue_created':'issue.created','jira:issue_updated':'issue.updated',
               'comment_created':'comment.created','comment_updated':'comment.updated'}
    event = mapping.get(hook, '')
    for entry in items(change.get('items')):
        entry = obj(entry)
        # Equal display values do not qualify as a transition, even when a target ID is present.
        if hook == 'jira:issue_updated' and entry.get('fromString') != entry.get('toString') and _jira_change_matches(t, entry):
            event = t.event
    return event


def _normalize_jira(t, p):
    issue, change = obj(p.get('issue')), obj(p.get('changelog'))
    fields, comment = obj(issue.get('fields')), obj(p.get('comment'))
    if t.project and obj(fields.get('project')).get('key') != t.project:
        return None
    if t.assignee_id and obj(fields.get('assignee')).get('accountId') != t.assignee_id:
        return None
    if t.label and t.label not in items(fields.get('labels')):
        return None
    if t.epic and (obj(fields.get('parent')).get('key') or fields.get('customfield_10014')) != t.epic:
        return None
    status = text(obj(fields.get('status')).get('name'))
    event = _jira_event(t, p.get('webhookEvent'), change)
    title, body, url, item = fields.get('summary'), comment.get('body') or fields.get('description'), issue.get('self'), issue.get('key')
    if isinstance(body, dict):
        body = json.dumps(body, ensure_ascii=False)  # Atlassian document format.
    desc = fields.get('description')
    if isinstance(desc, dict):
        desc = json.dumps(desc, ensure_ascii=False)
    cmt = comment.get('body')
    if isinstance(cmt, dict):
        cmt = json.dumps(cmt, ensure_ascii=False)
    text_fields: dict[str, str] = {}
    if text(title):
        text_fields['title'] = text(title)
    if text(desc):
        text_fields['description'] = text(desc)
    if text(cmt):
        text_fields['comment'] = text(cmt)
    if text(body):
        text_fields['body'] = text(body)
    labels = [x for x in items(fields.get('labels')) if isinstance(x, str)]
    author = obj(comment.get('author') or p.get('user'))
    extra: dict[str, object] = {'text_fields': text_fields, 'labels': labels, 'state': status}
    if author:
        extra['actor'] = EventActor(
            username=text(author.get('displayName') or author.get('name')),
            id=scalar(author.get('accountId')),
            is_bot=author.get('accountType') == 'app',
        ).model_dump(mode='json')
    return _EventFields(event=event, status=status, title=title, body=body, url=url, item=item, extra=extra)


def _normalize_pylon(t, p):
    # Pylon outgoing workflow actions supply the issue and changed fields.
    event = text(p.get('event_type') or p.get('event') or p.get('type'))
    data = obj(p.get('data') or p.get('issue'))
    data = obj(data.get('issue')) or data
    aliases = {'issue_created':'issue.created','issue_tag_added':'issue.tag_added','issue_status_changed':'issue.status_changed'}
    event = aliases.get(event, event)
    status = text(data.get('state') or data.get('status'))
    tags = [text(x) if isinstance(x,str) else text(obj(x).get('name')) for x in items(data.get('tags'))]
    if t.label and t.label not in tags and p.get('tag') != t.label:
        return None
    title = data.get('title')
    body = data.get('body_html') or data.get('description')
    text_fields: dict[str, str] = {}
    if text(title):
        text_fields['title'] = text(title)
    if text(body):
        text_fields['description'] = text(body)
        text_fields['body'] = text(body)
    return _EventFields(event=event, status=status, title=title,
                        body=body,
                        url=data.get('link') or data.get('url'), item=data.get('id'),
                        extra={'text_fields': text_fields, 'labels': tags, 'state': status})


def _normalize_pagerduty(t, p):
    envelope = obj(p.get('event'))
    data = obj(envelope.get('data'))
    event = text(envelope.get('event_type'))
    if t.service_id and obj(data.get('service')).get('id') != t.service_id:
        return None
    if t.urgency and data.get('urgency') != t.urgency:
        return None
    title, body, url, item = data.get('title'), data.get('description'), data.get('html_url'), data.get('id')
    status = text(data.get('status'))
    text_fields: dict[str, str] = {}
    if text(title):
        text_fields['title'] = text(title)
    if text(body):
        text_fields['description'] = text(body)
        text_fields['body'] = text(body)
    return _EventFields(event=event, title=title, body=body, url=url, item=item, status=status,
                        extra={'text_fields': text_fields, 'state': status})


def _slack_event_fields(t, data, reaction):
    if reaction:
        item = obj(data.get('item'))
        if item.get('type') != 'message' or data.get('reaction') != t.reaction:
            return None
        body = 'Reaction :' + t.reaction + ': added to this Slack message.'
        ts = item.get('ts')
        if t.text_contains or t.text_starts_with:  # Reactions do not carry the message text.
            return None
        return 'reaction.added', body, ts
    if data.get('type') != 'message' or data.get('subtype') not in {None,'bot_message','file_share'}:
        return None
    if data.get('thread_ts') and not t.include_thread_replies:
        return None
    return 'message.posted', text(data.get('text')), data.get('ts')


def _normalize_slack(t, p):
    data = obj(p.get('event'))
    reaction = data.get('type') == 'reaction_added'
    channel = obj(data.get('item')).get('channel') if reaction else data.get('channel')
    if t.channel_id and channel != t.channel_id:
        return None
    if not isinstance(channel, str) or not re.fullmatch(r'[CG][A-Z0-9]{7,30}', channel):
        return None
    if data.get('hidden') or p.get('is_ext_shared_channel') or data.get('is_ext_shared_channel'):
        return None
    fields = _slack_event_fields(t, data, reaction)
    if fields is None:
        return None
    event, body, ts = fields
    if not isinstance(ts, str) or not re.fullmatch(r'\d{10,16}\.\d{1,9}', ts):
        return None
    bot = bool(data.get('bot_id') or data.get('bot_profile') or data.get('subtype') == 'bot_message')
    title, item = 'Slack event in ' + channel, channel + ':' + text(ts)
    extra = {'channel':channel,'message_ts':text(ts),'user':text(data.get('user'))}
    return _EventFields(event=event, body=body, title=title, item=item, bot=bot, extra=extra)


def _default_webhook_event(t, p, payload) -> NormalizedEvent:
    event = text(p.get('event')) if t.event != '*' else '*'
    title = text(p.get('title'))
    description = text(p.get('description'))
    comment = text(p.get('comment'))
    body = p.get('body')
    body_text = text(body) if body is not None else json.dumps(payload, ensure_ascii=False)
    text_fields: dict[str, str] = {}
    if title:
        text_fields['title'] = title
    if description:
        text_fields['description'] = description
    if comment:
        text_fields['comment'] = comment
    if body_text:
        text_fields['body'] = body_text
    raw_actor = obj(p.get('actor') or p.get('author') or p.get('sender'))
    actor = EventActor(
        username=text(raw_actor.get('username') or raw_actor.get('login') or raw_actor.get('name')),
        id=scalar(raw_actor.get('id')),
        is_bot=bool(raw_actor.get('is_bot') or raw_actor.get('bot') or raw_actor.get('type') == 'Bot'),
        is_system=bool(raw_actor.get('is_system') or raw_actor.get('system')),
    )
    labels = _extract_string_list(p.get('labels') or p.get('tags'))
    paths = _extract_string_list(p.get('paths'))
    branch = text(p.get('branch') or p.get('ref')).removeprefix('refs/heads/')
    target_branch = text(p.get('target_branch')).removeprefix('refs/heads/')
    return NormalizedEvent(
        provider=t.provider,
        event_type=event,
        action=text(p.get('action')),
        resource_type=text(p.get('resource_type')),
        resource_id=scalar(p.get('id') or p.get('resource_id')),
        url=text(p.get('url')),
        actor=actor,
        text_fields=text_fields,
        mentions=extract_event_mentions(text_fields),
        labels=labels,
        state=text(p.get('state') or p.get('status')),
        conclusion=text(p.get('conclusion')),
        ref=EventRef(branch=branch, target_branch=target_branch, sha=text(p.get('sha')), paths=paths),
        payload=dict(p),
    )


def _normalize_webhook(t, p, payload):
    if t.payload_pattern:
        try:
            SchemaValidator(core_schema.str_schema(pattern=t.payload_pattern)).validate_python(json.dumps(payload, ensure_ascii=False))
        except Exception:
            return None
    if t.webhook_envelope is not None:
        env = t.webhook_envelope.extract(p, provider=t.provider, default_event=t.event)
        title = env.text_fields.get('title') or 'Webhook event'
        body = next(
            (env.text_fields[k] for k in ('comment', 'note', 'body', 'description', 'text') if env.text_fields.get(k)),
            json.dumps(payload, ensure_ascii=False),
        )
        return _EventFields(
            event=env.event_type if t.event != '*' else '*',
            action=env.action,
            title=title,
            body=body,
            url=env.url,
            item=env.resource_id,
            branch=env.ref.branch,
            status=env.state,
            conclusion=env.conclusion,
            bot=env.actor.is_bot,
            extra={
                'resource_type': env.resource_type,
                'resource_id': env.resource_id,
                'actor': env.actor.model_dump(mode='json'),
                'text_fields': dict(env.text_fields),
                'mentions': list(env.mentions),
                'labels': list(env.labels),
                'state': env.state,
                'ref': env.ref.model_dump(mode='json'),
                'target_branch': env.ref.target_branch,
                'paths': list(env.ref.paths),
                'sha': env.ref.sha,
            },
        )
    env = _default_webhook_event(t, p, payload)
    title = p.get('title') or 'Webhook event'
    body = p.get('body')
    if body is None:
        body = json.dumps(payload, ensure_ascii=False)
    return _EventFields(
        event=env.event_type,
        action=env.action,
        title=title,
        body=body,
        url=env.url,
        item=env.resource_id,
        branch=env.ref.branch,
        status=env.state,
        conclusion=env.conclusion,
        bot=env.actor.is_bot,
        extra={
            'actor': env.actor.model_dump(mode='json'),
            'text_fields': dict(env.text_fields),
            'mentions': list(env.mentions),
            'labels': list(env.labels),
            'state': env.state,
            'ref': env.ref.model_dump(mode='json'),
            'target_branch': env.ref.target_branch,
            'paths': list(env.ref.paths),
            'sha': env.ref.sha,
        },
    )


def _event_from_fields(t, fields: _EventFields, payload: Mapping[str, Any]) -> NormalizedEvent:
    extra = fields.extra
    raw_fields = extra.get('text_fields')
    if isinstance(raw_fields, dict):
        text_fields = {str(k): str(v) for k, v in raw_fields.items() if v}
    else:
        text_fields = {}
        title = text(fields.title)
        body = text(fields.body)
        if title:
            text_fields['title'] = title
        if body:
            text_fields['body'] = body
            if t.provider == 'gitlab' and t.event == 'note.merge_request':
                text_fields.setdefault('note', body)
    raw_actor = extra.get('actor')
    if isinstance(raw_actor, dict):
        actor = EventActor.model_validate(raw_actor)
    else:
        actor = EventActor(
            username=text(extra.get('user') or obj(payload.get('sender')).get('login') or obj(payload.get('user')).get('username')),
            id=scalar(extra.get('user_id') or obj(payload.get('sender')).get('id') or obj(payload.get('user')).get('id')),
            is_bot=fields.bot,
            is_system=bool(obj(payload.get('object_attributes')).get('system')),
        )
    raw_ref = extra.get('ref')
    if isinstance(raw_ref, dict):
        ref = EventRef.model_validate(raw_ref)
    else:
        raw_paths = extra.get('paths')
        paths = tuple(str(x) for x in raw_paths) if isinstance(raw_paths, (list, tuple)) else ()
        ref = EventRef(
            branch=fields.branch,
            target_branch=text(extra.get('target_branch')),
            sha=text(extra.get('sha')),
            paths=paths,
        )
    raw_labels = extra.get('labels')
    labels = tuple(str(x) for x in raw_labels) if isinstance(raw_labels, (list, tuple)) else ()
    return NormalizedEvent(
        provider=t.provider,
        event_type=fields.event,
        action=fields.action,
        resource_type=text(extra.get('resource_type')),
        resource_id=text(fields.item),
        url=text(fields.url),
        actor=actor,
        text_fields=text_fields,
        mentions=extract_event_mentions(text_fields),
        labels=labels,
        state=text(extra.get('state')) or fields.status,
        conclusion=fields.conclusion,
        ref=ref,
        payload=dict(payload),
    )


def _finish_event(t, fields: _EventFields, payload: Mapping[str, Any] | None = None):
    if (fields.event != t.event or (t.action and fields.action != t.action)
            or (t.branch and fields.branch != t.branch) or (t.status and fields.status != t.status)
            or (t.conclusion and fields.conclusion != t.conclusion)):
        return None
    if t.sender_type != 'any' and (t.sender_type == 'bot') != fields.bot:
        return None
    content = text(fields.body)
    if t.text_contains and t.text_contains.casefold() not in content.casefold():
        return None
    if t.text_starts_with and not content.lstrip().startswith(t.text_starts_with):
        return None
    extra = dict(fields.extra)
    if t.filters is not None or t.mention:
        env = _event_from_fields(t, fields, payload or {})
        compiled = compile_trigger_filters(t)
        mention_ok, matched = _matched_mention(env, compiled)
        if not mention_ok or not evaluate_filters(env, compiled):
            return None
        if matched:
            extra['mention'] = matched
    return {'provider':t.provider,'event':fields.event,'action':fields.action,'item':text(fields.item),
            'title':text(fields.title),'body':content,'url':text(fields.url),'status':fields.status,
            'conclusion':fields.conclusion,'branch':fields.branch,**extra}


_NORMALIZERS = {
    'session': _normalize_session,
    'gitlab': _normalize_gitlab,
    'linear': _normalize_linear,
    'youtrack': _normalize_youtrack,
    'jira': _normalize_jira,
    'pylon': _normalize_pylon,
    'pagerduty': _normalize_pagerduty,
    'slack': _normalize_slack,
}


def normalize(t, payload, event_header=''):
    p = obj(payload)
    if t.webhook_connector is not None:
        event = t.webhook_connector.extract(t.event, p)
        filters = compile_trigger_filters(t)
        if event is None or not evaluate_filters(event, filters):
            return None
        return event.to_context(matched_mention=_matched_mention(event, filters)[1])
    if t.webhook_mapping is not None:
        return _normalize_mapped(t, p)
    if t.provider == 'github':
        fields = _normalize_github(t, p, event_header)
    else:
        handler = _NORMALIZERS.get(t.provider)
        fields = handler(t, p) if handler is not None else _normalize_webhook(t, p, payload)
    return _finish_event(t, fields, p) if fields is not None else None


def _mapped_webhook_example(t):
    payload = {}
    mapping = t.webhook_mapping
    sample = {'string': 'Example', 'integer': 1, 'boolean': True}
    fields = {binding.path: sample[binding.type] for binding in mapping.inputs}
    for path, value in ((mapping.resource_path, 'item-1'), (mapping.version_path, 'rev-1')):
        fields.setdefault(path, value)
    fields[mapping.event_path] = t.event
    for path, value in fields.items():
        target = payload
        for segment in path[:-1]:
            target = target.setdefault(segment, {})
        target[path[-1]] = value
    return payload


def _session_example(t):
    return {'event':'message.posted', 'session_id':t.session_id or '0' * 32, 'message_id':123,
            'body':(t.text_starts_with or '') + ' ' + (t.text_contains or 'This still fails; please investigate.'),
            'conversation':[{'role':'assistant','content':'The previous attempt is ready to check.'}],
            'context_truncated':False}


def _github_example(t):
    kind = t.event.partition('.')[0]
    action = _github_action(t, fallback='completed' if kind == 'check_run' else 'opened')
    content = t.text_starts_with or t.text_contains or 'Example context'
    issue = {'number':123,'title':'Example issue','body':content,'labels':[{'name':t.label}]}
    payload = {'action':action,'repository':{'id':t.repository_id,'full_name':t.repository},
               'sender':{'type':'Bot' if t.sender_type == 'bot' else 'User'}}
    if kind in {'issues','issue_comment'}:
        payload['issue'] = issue
    elif kind.startswith('pull_request'):
        payload['pull_request'] = issue | {'head':{'ref':t.branch or 'main'}}
    if kind in {'issue_comment','pull_request_review_comment'}:
        payload['comment'] = {'id':321,'body':content}
    elif kind == 'pull_request_review':
        payload['review'] = {'id':321,'body':content}
    elif kind == 'check_run':
        payload['check_run'] = {'id':123,'name':'Tests','status':'completed','conclusion':t.conclusion or 'failure',
            'check_suite':{'head_branch':t.branch or 'main'},'output':{'summary':content}}
    elif kind == 'push':
        payload.update({'ref':'refs/heads/'+(t.branch or 'main'),'after':'example-sha','head_commit':{'message':content}})
        payload.pop('action')
    if action == 'labeled':
        payload['label'] = {'name':t.label}
    return payload


def _linear_example(t):
    return {'type':'Issue','action':'create' if t.event=='issue.created' else 'update',
        'data':{'id':'example-issue','identifier':'TEAM-123','title':'Example issue','teamId':t.team_id,
            'assigneeId':t.assignee_id or 'example-assignee','labelIds':[t.label_id or 'example-label'],'stateId':t.status or 'state-new','priority':t.priority if t.priority is not None else 1},
        'updatedFrom':{'assigneeId':None,'labelIds':[],'teamId':'old-team','priority':0 if t.priority == 4 else 4,'stateId':'state-old'}}


def _slack_example(t):
    event = {'type':'message','channel':t.channel_id or 'C12345678','text':(t.text_starts_with or t.text_contains or 'Please investigate')+' example','ts':'1234567890.123456','user':'U12345678'}
    if t.event == 'reaction.added':
        event = {'type':'reaction_added','reaction':t.reaction,'item':{'type':'message','channel':event['channel'],'ts':event['ts']},'user':'U12345678'}
    if t.sender_type == 'bot':
        event['bot_id'] = 'B12345678'
    return {'event':event}


def _jira_example(t):
    if t.event == 'issue.created':
        hook = 'jira:issue_created'
    elif t.event.startswith('comment.'):
        hook = 'comment_' + t.event.split('.')[1]
    else:
        hook = 'jira:issue_updated'
    return {'webhookEvent':hook,'issue':{'key':'PROJ-123','fields':{'summary':'Example issue','description':'Example context',
        'project':{'key':t.project or 'PROJ'},'status':{'name':t.status or 'In Progress'},'assignee':{'accountId':t.assignee_id or 'user-id'},'labels':[t.label or 'taskonaut'],'parent':{'key':t.epic}}},
        'comment':{'body':t.text_starts_with or t.text_contains or 'Please investigate'},
        'changelog':{'items':[{'field':'labels','fromString':'','toString':t.label or 'taskonaut'},
            {'field':'status','fromString':'Todo','toString':t.status or 'In Progress'},
            {'field':'assignee','fromString':None,'toString':'Example user','to':t.assignee_id or 'user-id'}]}}


def _pylon_example(t):
    return {'event_type':t.event,'data':{'id':'issue-123','title':'Customer issue','description':'Example context','status':t.status or 'open','tags':[t.label or 'bug']}}


def _pagerduty_example(t):
    return {'event':{'id':'event-123','event_type':t.event,'data':{'id':'incident-123','title':'Service unavailable',
        'service':{'id':t.service_id or 'PSERVICE'},'urgency':t.urgency or 'high','status':t.status or 'triggered'}}}


def _webhook_example(t):
    if t.webhook_connector is not None:
        return t.webhook_connector.select(t.event).example()
    return {'id':'example-123','event':t.event if t.event!='*' else 'build.ready','title':'Example event','body':'Context for the workflow.'}


_EXAMPLES = {
    'session': _session_example,
    'github': _github_example,
    'linear': _linear_example,
    'slack': _slack_example,
    'jira': _jira_example,
    'pylon': _pylon_example,
    'pagerduty': _pagerduty_example,
}


def example(t, *, endpoint: str = "https://gitlab.example"):
    if t.provider == 'planfix':
        return {
            'event': t.event, 'account': t.account, 'project_id': int(t.project),
            'task_id': 123, 'transition_id': 'example-transition',
        }
    if t.webhook_mapping is not None:
        return _mapped_webhook_example(t)
    if t.provider == 'gitlab':
        return integration_events.gitlab_example(t, endpoint)
    if t.provider == 'youtrack':
        return integration_events.youtrack_example(t)
    return _EXAMPLES.get(t.provider, _webhook_example)(t)


def sources(row):
    # Load old single-trigger drafts without discarding them during the upgrade.
    definition = json.loads(row['definition'])
    if 'triggers' in definition:
        return [(t['id'], EventTrigger.model_validate(t['event'])) for t in definition['triggers'] if t.get('event')]
    event = definition.get('event')
    if not event:
        return []
    event = {k:v for k,v in event.items() if k != 'max_runs_per_hour'}
    return [('default', EventTrigger.model_validate(event))]
