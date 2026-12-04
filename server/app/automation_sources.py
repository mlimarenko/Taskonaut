"""Provider event vocabularies, scoped filters, and complete attributed agent context."""
import json
import re
from typing import Annotated, Literal

from markdown_it import MarkdownIt
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_core import SchemaValidator, core_schema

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
    'youtrack': [('issue.created','Issue created')],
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
# Keep escapes and character references separate from literal prose.
_MENTION_MARKDOWN = MarkdownIt('commonmark').disable('text_join')


def obj(value):
    return value if isinstance(value, dict) else {}


def text(value):
    return value if isinstance(value, str) else ''


def scalar(value):
    return str(value) if isinstance(value, (str, int)) else ''


def items(value):
    return value if isinstance(value, list) else []


JsonPath = Annotated[tuple[Annotated[str, Field(min_length=1, max_length=128)], ...],
                     Field(min_length=1, max_length=8)]
InputName = Annotated[str, Field(pattern=r'^[A-Za-z][A-Za-z0-9_]{0,63}$')]
_SCALAR_TYPES = {"string": str, "integer": int, "boolean": bool}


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

    @model_validator(mode='after')
    def valid_filters(self):
        if self.provider != 'planfix' and self.account:
            raise ValueError('A Planfix account is only valid for Planfix sources.')
        if self.provider == 'planfix':
            allowed = {'provider', 'event', 'account', 'project', 'webhook_mapping'}
            if self.event != PLANFIX_TASK_EVENT:
                raise ValueError('Planfix sources support only the ready-task event.')
            if not re.fullmatch(PLANFIX_ACCOUNT, self.account):
                raise ValueError('Enter the exact HTTPS Planfix account REST root ending in /rest.')
            if not re.fullmatch(PLANFIX_NUMBER, self.project):
                raise ValueError('Choose the exact numeric Planfix project.')
            if any(
                getattr(self, name) != field.default
                for name, field in type(self).model_fields.items() if name not in allowed
            ):
                raise ValueError('Planfix ready-task sources support only an exact account and numeric project.')
            if self.webhook_mapping is not None and self.webhook_mapping != PLANFIX_MAPPING:
                raise ValueError('Planfix ready-task sources use the fixed task template.')
            self.webhook_mapping = PLANFIX_MAPPING
        elif self.webhook_mapping is not None:
            allowed = {'provider', 'event', 'webhook_mapping'}
            if self.provider != 'webhook' or self.event == '*' or any(
                getattr(self, name) != field.default
                for name, field in type(self).model_fields.items() if name not in allowed
            ):
                raise ValueError('A mapped webhook needs an exact event and cannot use provider filters.')
        if self.session_id and (self.provider != 'session' or not re.fullmatch(
            r'(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})', self.session_id
        )):
            raise ValueError('Session filters require a session source and an exact product session ID.')
        if self.provider == 'session':
            allowed = {'provider', 'event', 'session_id', 'text_contains', 'text_starts_with', 'sender_type'}
            if self.sender_type == 'bot' or any(
                getattr(self, name) != field.default for name, field in type(self).model_fields.items() if name not in allowed
            ):
                raise ValueError('Session messages support only session ID and text filters, from human senders.')
        supported = dict(EVENT_CHOICES[self.provider])
        legacy_github = self.provider == 'github' and self.event.split('.')[0] in supported
        if self.provider != 'webhook' and self.event not in supported and not legacy_github:
            raise ValueError('Choose a supported event for this integration.')
        if (self.provider == 'gitlab' or self.provider == 'github' and self.repository_id is None) and not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+', self.repository):
            raise ValueError('Choose an exact repository or GitLab project path.')
        if self.mention and (
            self.provider != 'gitlab' or self.event != 'note.merge_request'
            or self.sender_type == 'bot' or self.action not in {'', 'create'}
            or not re.fullmatch(r'@[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?', self.mention)
        ):
            raise ValueError('Enter one @username for a new GitLab merge request comment.')
        if self.provider == 'linear':
            if not re.fullmatch(UUID, self.team_id):
                raise ValueError('A Linear team ID is required.')
            for value in (self.assignee_id, self.label_id):
                if value and not re.fullmatch(UUID, value):
                    raise ValueError('Linear user and label IDs must be UUIDs.')
        if self.provider == 'slack':
            if self.channel_id and not re.fullmatch(r'[CG][A-Z0-9]{7,30}', self.channel_id):
                raise ValueError('Choose a Slack channel ID (C… or G…).')
            if self.event == 'reaction.added' and not self.reaction:
                raise ValueError('Choose a reaction name, such as rotating_light.')
            if self.event == 'reaction.added' and (self.text_contains or self.text_starts_with or self.sender_type == 'bot'):
                raise ValueError('Reaction events support channel and emoji filters, not message text or bot filters.')
            if not self.channel_id and not any((self.text_contains,self.text_starts_with,self.reaction,self.sender_type != 'any')):
                raise ValueError('Across-channel Slack triggers need a message, reaction, or sender filter.')
        if self.provider == 'youtrack':
            allowed = {'provider', 'event', 'project', 'text_contains'}
            if self.event != 'issue.created':
                raise ValueError('YouTrack sources support only newly created issues.')
            if not re.fullmatch(r'[0-9]+-[0-9]+', self.project):
                raise ValueError('Choose the exact YouTrack project ID (for example 0-1).')
            if any(
                getattr(self, name) != field.default
                for name, field in type(self).model_fields.items() if name not in allowed
            ):
                raise ValueError('YouTrack issue sources support only a project and literal text filter.')
        if self.payload_pattern:
            try:
                SchemaValidator(core_schema.str_schema(pattern=self.payload_pattern))
            except Exception:
                raise ValueError('Use a valid regular expression without lookarounds or backreferences.') from None
        return self


def _github_action(trigger: EventTrigger, *, fallback: str = '') -> str:
    """Resolve explicit and legacy actions before applying event defaults."""
    kind, _, legacy_action = trigger.event.partition('.')
    return trigger.action or legacy_action or GITHUB_DEFAULT_ACTIONS.get(kind, fallback)


def gitlab_event_matches_installation(payload, endpoint: str) -> bool:
    project = obj(obj(payload).get('project'))
    path = text(project.get('path_with_namespace'))
    if not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+', path):
        return False
    expected = f'{endpoint}/{path}'
    return project.get('web_url') == expected


def _literal_gitlab_mention(body, mention):
    pattern = r'(?<![\w.@/+\-\\])(?ai:' + re.escape(mention) + r')(?![\w@/+-]|\.[\w.-])'
    content = text(body)
    if not re.search(pattern, content):
        return False
    quotes = 0
    for token in _MENTION_MARKDOWN.parse(content):
        if token.type == 'blockquote_open':
            quotes += 1
        elif token.type == 'blockquote_close':
            quotes -= 1
        elif token.type == 'inline' and quotes == 0:
            links = 0
            for child in token.children or ():
                if child.type == 'link_open':
                    links += 1
                elif child.type == 'link_close':
                    links -= 1
                elif child.type == 'text' and links == 0 and re.search(pattern, child.content):
                    return True
    return False


def _gitlab_context(t, p):
    project = obj(p.get('project'))
    project_id = project.get('id')
    if (type(project_id) is not int or project_id <= 0 or project_id != t.repository_id
            or text(project.get('path_with_namespace')).casefold() != t.repository.casefold()
            or ('project_id' in p and (type(p['project_id']) is not int or p['project_id'] != project_id))):
        return None
    data = obj(p.get('object_attributes'))
    event, action = text(p.get('object_kind')), text(data.get('action'))
    if event == 'note':
        event = {'MergeRequest': 'note.merge_request', 'Issue': 'note.issue'}.get(text(data.get('noteable_type')), '')
    if event != t.event:
        return None
    user = obj(p.get('user'))
    bot = bool(user.get('bot') or data.get('system'))
    mr = obj(p.get('merge_request')) if event == 'note.merge_request' else data if event == 'merge_request' else None
    extra = {'repository': t.repository, 'repository_id': project_id, 'sha': text(data.get('sha') or p.get('after'))}
    if mr is not None:
        mr_id, iid = mr.get('id'), mr.get('iid')
        sha = text(obj(mr.get('last_commit')).get('id'))
        if (type(mr_id) is not int or mr_id <= 0 or type(iid) is not int or iid <= 0
                or type(mr.get('target_project_id')) is not int or mr['target_project_id'] != project_id
                or not re.fullmatch(r'[0-9a-f]{40}', sha)):
            return None
        extra.update(mr_id=mr_id, iid=iid, sha=sha)
    if event == 'note.merge_request':
        note_id = data.get('id')
        if (action != 'create' or data.get('system') or mr.get('state') != 'opened'
                or type(note_id) is not int or note_id <= 0
                or type(data.get('project_id')) is not int or data['project_id'] != project_id
                or type(data.get('noteable_id')) is not int or data['noteable_id'] != mr['id']):
            return None
        if t.mention and (
            bot or not text(user.get('username'))
            or '@' + text(user.get('username')).casefold() == t.mention.casefold()
            or not _literal_gitlab_mention(data.get('note'), t.mention)
        ):
            return None
        extra['note_id'] = note_id
        if t.mention:
            extra['mention'] = t.mention.casefold()
    target = mr if mr is not None else data
    branch = text(p.get('ref') or target.get('ref') or target.get('source_branch')).removeprefix('refs/heads/')
    title = target.get('title') or obj(p.get('issue')).get('title') or (event + ' · ' + branch)
    body, url = data.get('note') or data.get('description'), data.get('url')
    item = t.repository + ':' + scalar(data.get('iid') or data.get('id') or p.get('after'))
    if mr is not None:
        item = t.repository + ':' + str(mr['iid'])
        url = f"{text(project.get('web_url'))}/-/merge_requests/{mr['iid']}"
        if event == 'note.merge_request':
            url += f"#note_{extra['note_id']}"
    status = text(target.get('status') or target.get('state'))
    return event, action, title, body, url, item, status, branch, bot, extra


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


def normalize(t, payload, event_header=''):
    p = obj(payload)
    if t.webhook_mapping is not None:
        mapped = _mapped_webhook(t, p)
        if mapped is None:
            return None
        if t.provider == 'planfix':
            return _planfix_context(t, mapped)
        return {'provider': 'webhook', **mapped}
    event, action, title, body, url, item, branch, status, conclusion = '', '', '', '', '', '', '', '', ''
    extra = {}
    bot = False
    if t.provider == 'session':
        if t.session_id and p.get('session_id') != t.session_id:return None
        event = text(p.get('event'))
        title, body, url = 'Session message', p.get('body'), p.get('url')
        item = scalar(p.get('session_id')) + ':' + scalar(p.get('message_id'))
        extra = {'session_id':text(p.get('session_id')), 'message_id':p.get('message_id'),
                 'user_id':text(p.get('user_id')),
                 'conversation':[{**{key:obj(m)[key] for key in ('id','user_id','created_at','input_kind','source','response_to_id') if key in obj(m)},
                                  'role':text(obj(m).get('role')), 'content':text(obj(m).get('content'))}
                                 for m in items(p.get('conversation'))],
                 'context_truncated':bool(p.get('context_truncated'))}
    elif t.provider == 'github':
        if t.repository_id is None or type(obj(p.get('repository')).get('id')) is not int or obj(p.get('repository'))['id'] != t.repository_id:
            return None
        action, event = text(p.get('action')), event_header
        bot = obj(p.get('sender')).get('type') == 'Bot'
        issue, pr = obj(p.get('issue')), obj(p.get('pull_request'))
        data = issue if event in {'issues','issue_comment'} else pr
        if event in {'issues','issue_comment'} and not issue or event in {'pull_request','pull_request_review','pull_request_review_comment'} and not pr:
            return None
        detail = obj(p.get('comment') or p.get('review') or p.get('check_run'))
        if event == 'issues' and issue.get('pull_request'):
            return None
        if event in GITHUB_DEFAULT_ACTIONS and action != _github_action(t):
            return None
        if event == 'check_run':
            if action != 'completed':
                return None
            data = detail
            status, conclusion = text(data.get('status')), text(data.get('conclusion'))
        if t.label:
            labels = [obj(x).get('name') for x in items(data.get('labels'))]
            if action == 'labeled':
                if text(obj(p.get('label')).get('name')) != t.label:return None
            elif t.label not in labels:
                return None
        branch = text(p.get('ref') or obj(pr.get('head')).get('ref') or obj(data.get('check_suite')).get('head_branch')).removeprefix('refs/heads/')
        title = data.get('title') or data.get('name') or ('Push to ' + branch)
        body = detail.get('body') or data.get('body') or obj(p.get('head_commit')).get('message') or obj(data.get('output')).get('summary')
        url = detail.get('html_url') or data.get('html_url') or data.get('details_url') or p.get('compare')
        item = str(t.repository_id) + ':' + scalar(data.get('number') or data.get('id') or p.get('after'))
        extra = {'repository_id':t.repository_id,'repository':text(obj(p.get('repository')).get('full_name')), 'sha':text(data.get('head_sha') or p.get('after'))}
        if '.' in t.event:
            event += '.' + action
    elif t.provider == 'gitlab':
        gitlab = _gitlab_context(t, p)
        if gitlab is None:
            return None
        event, action, title, body, url, item, status, branch, bot, extra = gitlab
    elif t.provider == 'linear':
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
        changes = {'issue.status_changed':'stateId','issue.priority_changed':'priority','issue.assigned':'assigneeId','issue.moved':'teamId'}
        if p.get('action') == 'create':
            event = 'issue.created'
        elif p.get('action') == 'update':
            field = changes.get(t.event)
            if field and field in previous and previous[field] != data.get(field) and (field != 'assigneeId' or data.get(field)):
                event = t.event
            if t.event == 'issue.labeled':
                added = set(x for x in items(data.get('labelIds')) if isinstance(x,str)) - set(x for x in items(previous.get('labelIds')) if isinstance(x,str))
                if 'labelIds' in previous and added and (not t.label_id or t.label_id in added):
                    event = t.event
        title, body, url, item = data.get('title'), data.get('description'), p.get('url'), data.get('identifier') or data.get('id')
    elif t.provider == 'youtrack':
        issue = obj(p.get('issue'))
        event = text(p.get('event'))
        if event != 'issue.created' or not issue:
            return None
        if text(obj(issue.get('project')).get('id')) != t.project:
            return None
        if not isinstance(issue.get('id'), str) or not issue['id']:
            return None
        # Title and description are both part of the source's text filter.
        title = issue.get('summary')
        body = (text(issue.get('summary')).strip() + '\n' + text(issue.get('description'))).strip()
        item = issue['id']
        readable = text(issue.get('idReadable'))
        base = text(p.get('base_url')).rstrip('/')
        url = base + '/issue/' + readable if base and readable else ''
        extra = {'project': t.project}
    elif t.provider == 'jira':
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
        hook = p.get('webhookEvent')
        mapping = {'jira:issue_created':'issue.created','jira:issue_updated':'issue.updated',
                   'comment_created':'comment.created','comment_updated':'comment.updated'}
        event = mapping.get(hook, '')
        for entry in items(change.get('items')):
            entry = obj(entry)
            if hook == 'jira:issue_updated' and entry.get('fromString') != entry.get('toString'):
                field = entry.get('field')
                if t.event == 'issue.labeled' and field == 'labels':
                    added = set(text(entry.get('toString')).split()) - set(text(entry.get('fromString')).split())
                    if added and (not t.label or t.label in added):event=t.event
                elif (t.event,field) in {('issue.status_changed','status'),('issue.assigned','assignee')}:
                    if field != 'assignee' or entry.get('to'):event=t.event
        title, body, url, item = fields.get('summary'), comment.get('body') or fields.get('description'), issue.get('self'), issue.get('key')
        if isinstance(body,dict):body=json.dumps(body,ensure_ascii=False)  # Atlassian document format.
    elif t.provider == 'pylon':
        # Pylon outgoing workflow actions supply the issue and changed fields.
        event = text(p.get('event_type') or p.get('event') or p.get('type'))
        data = obj(p.get('data') or p.get('issue'))
        data = obj(data.get('issue')) or data
        aliases = {'issue_created':'issue.created','issue_tag_added':'issue.tag_added','issue_status_changed':'issue.status_changed'}
        event = aliases.get(event,event)
        status = text(data.get('state') or data.get('status'))
        tags = [text(x) if isinstance(x,str) else text(obj(x).get('name')) for x in items(data.get('tags'))]
        if t.label and t.label not in tags and p.get('tag') != t.label:return None
        title, body, url, item = data.get('title'), data.get('body_html') or data.get('description'), data.get('link') or data.get('url'), data.get('id')
    elif t.provider == 'pagerduty':
        envelope = obj(p.get('event'))
        data = obj(envelope.get('data'))
        event = text(envelope.get('event_type'))
        if t.service_id and obj(data.get('service')).get('id') != t.service_id:return None
        if t.urgency and data.get('urgency') != t.urgency:return None
        title, body, url, item = data.get('title'), data.get('description'), data.get('html_url'), data.get('id')
        status = text(data.get('status'))
    elif t.provider == 'slack':
        data = obj(p.get('event'))
        reaction = data.get('type') == 'reaction_added'
        channel = obj(data.get('item')).get('channel') if reaction else data.get('channel')
        if t.channel_id and channel != t.channel_id:return None
        if not isinstance(channel,str) or not re.fullmatch(r'[CG][A-Z0-9]{7,30}',channel):return None
        if data.get('hidden') or p.get('is_ext_shared_channel') or data.get('is_ext_shared_channel'):return None
        if reaction:
            if obj(data.get('item')).get('type') != 'message' or data.get('reaction') != t.reaction:return None
            event, body = 'reaction.added', 'Reaction :' + t.reaction + ': added to this Slack message.'
            ts = obj(data.get('item')).get('ts')
            if t.text_contains or t.text_starts_with:return None  # Reactions do not carry the message text.
        else:
            if data.get('type') != 'message' or data.get('subtype') not in {None,'bot_message','file_share'}:return None
            if data.get('thread_ts') and not t.include_thread_replies:return None
            event, body, ts = 'message.posted', text(data.get('text')), data.get('ts')
        if not isinstance(ts,str) or not re.fullmatch(r'\d{10,16}\.\d{1,9}',ts):return None
        bot = bool(data.get('bot_id') or data.get('bot_profile') or data.get('subtype') == 'bot_message')
        title, item = 'Slack event in ' + channel, channel + ':' + text(ts)
        extra = {'channel':channel,'message_ts':text(ts),'user':text(data.get('user'))}
    else:
        event = text(p.get('event')) if t.event != '*' else '*'
        title, body, url, item = p.get('title') or 'Webhook event', p.get('body'), p.get('url'), p.get('id')
        if body is None:body=json.dumps(payload,ensure_ascii=False)
        if t.payload_pattern:
            try:SchemaValidator(core_schema.str_schema(pattern=t.payload_pattern)).validate_python(json.dumps(payload,ensure_ascii=False))
            except Exception:return None
    if event != t.event or (t.action and action != t.action) or (t.branch and branch != t.branch) or (t.status and status != t.status) or (t.conclusion and conclusion != t.conclusion):return None
    if t.sender_type != 'any' and (t.sender_type == 'bot') != bot:return None
    content = text(body)
    if t.text_contains and t.text_contains.casefold() not in content.casefold():return None
    if t.text_starts_with and not content.lstrip().startswith(t.text_starts_with):return None
    return {'provider':t.provider,'event':event,'action':action,'item':text(item),
            'title':text(title),'body':content,'url':text(url),'status':status,'conclusion':conclusion,'branch':branch,**extra}


def example(t, *, endpoint: str = "https://gitlab.example"):
    if t.provider == 'planfix':
        return {
            'event': t.event, 'account': t.account, 'project_id': int(t.project),
            'task_id': 123, 'transition_id': 'example-transition',
        }
    if t.webhook_mapping is not None:
        payload = {}
        mapping = t.webhook_mapping
        sample = {"string": "Example", "integer": 1, "boolean": True}
        fields = {binding.path: sample[binding.type] for binding in mapping.inputs}
        for path, value in ((mapping.resource_path, "item-1"), (mapping.version_path, "rev-1")):
            fields.setdefault(path, value)
        fields[mapping.event_path] = t.event
        for path, value in fields.items():
            target = payload
            for segment in path[:-1]:
                target = target.setdefault(segment, {})
            target[path[-1]] = value
        return payload
    if t.provider == 'session':
        return {'event':'message.posted', 'session_id':t.session_id or '0' * 32, 'message_id':123,
                'body':(t.text_starts_with or '') + ' ' + (t.text_contains or 'This still fails; please investigate.'),
                'conversation':[{'role':'assistant','content':'The previous attempt is ready to check.'}],
                'context_truncated':False}
    if t.provider == 'github':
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
    if t.provider == 'linear':
        return {'type':'Issue','action':'create' if t.event=='issue.created' else 'update',
            'data':{'id':'example-issue','identifier':'TEAM-123','title':'Example issue','teamId':t.team_id,
                'assigneeId':t.assignee_id or 'example-assignee','labelIds':[t.label_id or 'example-label'],'stateId':t.status or 'state-new','priority':t.priority if t.priority is not None else 1},
            'updatedFrom':{'assigneeId':None,'labelIds':[],'teamId':'old-team','priority':0 if t.priority == 4 else 4,'stateId':'state-old'}}
    if t.provider == 'slack':
        event={'type':'message','channel':t.channel_id or 'C12345678','text':(t.text_starts_with or t.text_contains or 'Please investigate')+' example','ts':'1234567890.123456','user':'U12345678'}
        if t.event=='reaction.added':event={'type':'reaction_added','reaction':t.reaction,'item':{'type':'message','channel':event['channel'],'ts':event['ts']},'user':'U12345678'}
        if t.sender_type=='bot':event['bot_id']='B12345678'
        return {'event':event}
    if t.provider == 'gitlab':
        kind = t.event.split('.')[0]
        project_id = t.repository_id or 123
        content = ' '.join(filter(None, (t.text_starts_with, t.mention, t.text_contains))) or 'Example work'
        project = {'id': project_id, 'path_with_namespace': t.repository, 'web_url': f'{endpoint}/{t.repository}'}
        mr = {'id': 42, 'iid': 7, 'target_project_id': project_id, 'state': 'opened', 'title': 'Example MR',
              'source_branch': t.branch or 'main', 'last_commit': {'id': 'a' * 40}}
        data = {
            'id': 321, 'iid': 9, 'project_id': project_id, 'action': t.action or 'open',
            'status': t.status or 'failed', 'title': 'Example work', 'description': content,
        }
        payload = {'object_kind': kind, 'project': project, 'ref': 'refs/heads/' + (t.branch or 'main')}
        if kind == 'merge_request':
            data.update(mr, state=t.status or 'opened')
            data.pop('status')
        elif kind == 'note':
            data.update(action=t.action or 'create', note=content, system=False, noteable_id=mr['id'],
                        noteable_type='MergeRequest' if t.event == 'note.merge_request' else 'Issue')
            if t.event == 'note.merge_request':
                payload['merge_request'] = mr
        payload['object_attributes'] = data
        actor = 'example-developer' if t.mention.casefold() != '@example-developer' else 'other-developer'
        payload['user'] = {'username': actor, 'bot': t.sender_type == 'bot'}
        return payload
    if t.provider == 'jira':
        hook='jira:issue_created' if t.event=='issue.created' else 'comment_'+t.event.split('.')[1] if t.event.startswith('comment.') else 'jira:issue_updated'
        return {'webhookEvent':hook,'issue':{'key':'PROJ-123','fields':{'summary':'Example issue','description':'Example context',
            'project':{'key':t.project or 'PROJ'},'status':{'name':t.status or 'In Progress'},'assignee':{'accountId':t.assignee_id or 'user-id'},'labels':[t.label or 'taskonaut'],'parent':{'key':t.epic}}},
            'comment':{'body':t.text_starts_with or t.text_contains or 'Please investigate'},
            'changelog':{'items':[{'field':'labels','fromString':'','toString':t.label or 'taskonaut'},
                {'field':'status','fromString':'Todo','toString':t.status or 'In Progress'},
                {'field':'assignee','fromString':None,'toString':'Example user','to':t.assignee_id or 'user-id'}]}}
    if t.provider == 'pylon':
        return {'event_type':t.event,'data':{'id':'issue-123','title':'Customer issue','description':'Example context','status':t.status or 'open','tags':[t.label or 'bug']}}
    if t.provider == 'pagerduty':
        return {'event':{'id':'event-123','event_type':t.event,'data':{'id':'incident-123','title':'Service unavailable',
            'service':{'id':t.service_id or 'PSERVICE'},'urgency':t.urgency or 'high','status':t.status or 'triggered'}}}
    if t.provider == 'youtrack':
        content = t.text_contains or 'Support request'
        return {'event':'issue.created','base_url':'https://youtrack.example','issue':{
            'id':'2-123','idReadable':'SUPPORT-123','project':{'id':t.project or '0-1'},
            'summary':content,'description':content,'created':1,'updated':1}}
    return {'id':'example-123','event':t.event if t.event!='*' else 'build.ready','title':'Example event','body':'Context for the workflow.'}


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
