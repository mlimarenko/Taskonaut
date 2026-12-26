"""GitLab and YouTrack event validation, NormalizedEvent extractors, and payloads."""
import re

from ..event_values import items, obj, scalar, text

MR_NOTE_EVENT = 'note.merge_request'
ISSUE_CREATED_EVENT = 'issue.created'
COMMENT_CREATED_EVENT = 'comment.created'
_MENTION_HANDLE_RE = re.compile(r'@[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?')


def validate_trigger(t):
    if t.provider == 'gitlab' and not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+', t.repository):
        raise ValueError('Choose an exact repository or GitLab project path.')
    if t.mention and (
        t.sender_type == 'bot'
        or not _MENTION_HANDLE_RE.fullmatch(t.mention)
    ):
        raise ValueError('Enter one @username for a human-authored mention.')
    if t.provider == 'youtrack':
        allowed = {
            'provider', 'event', 'project', 'text_contains', 'text_starts_with',
            'mention', 'sender_type', 'label', 'status', 'filters',
        }
        if t.event not in {ISSUE_CREATED_EVENT, COMMENT_CREATED_EVENT}:
            raise ValueError('YouTrack sources support only newly created issues and comments.')
        if not re.fullmatch(r'[0-9]+-[0-9]+', t.project):
            raise ValueError('Choose the exact YouTrack project ID (for example 0-1).')
        if any(
            getattr(t, name) != field.default
            for name, field in type(t).model_fields.items() if name not in allowed
        ):
            raise ValueError('YouTrack sources support only project, text, mention, label, status, and filter settings.')


def gitlab_event_matches_installation(payload, endpoint: str) -> bool:
    project = obj(obj(payload).get('project'))
    path = text(project.get('path_with_namespace'))
    if not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+', path):
        return False
    expected = f'{endpoint}/{path}'
    return project.get('web_url') == expected


def _extract_gitlab_labels(p, target) -> tuple[str, ...]:
    raw = items(p.get('labels')) or items(target.get('labels'))
    out: list[str] = []
    for entry in raw:
        name = entry if isinstance(entry, str) else text(obj(entry).get('title') or obj(entry).get('name'))
        if name:
            out.append(name)
    return tuple(out)


def _extract_gitlab_paths(p) -> tuple[str, ...]:
    paths: list[str] = []
    seen: set[str] = set()
    for commit in items(p.get('commits')):
        entry = obj(commit)
        for key in ('added', 'modified', 'removed'):
            for path in items(entry.get(key)):
                if isinstance(path, str) and path and path not in seen:
                    seen.add(path)
                    paths.append(path)
    return tuple(paths)


def _extract_youtrack_labels(issue) -> tuple[str, ...]:
    out: list[str] = []
    for entry in items(issue.get('tags')):
        name = entry if isinstance(entry, str) else text(obj(entry).get('name'))
        if name:
            out.append(name)
    return tuple(out)


def _extract_youtrack_state(issue) -> str:
    direct = text(issue.get('state'))
    if direct:
        return direct
    for entry in items(issue.get('customFields')):
        field = obj(entry)
        if text(field.get('name')).casefold() == 'state':
            value = field.get('value')
            if isinstance(value, dict):
                return text(value.get('name'))
            if isinstance(value, str):
                return value
    return ''


def _gitlab_context_project(t, p):
    project = obj(p.get('project'))
    project_id = project.get('id')
    if (type(project_id) is not int or project_id <= 0 or project_id != t.repository_id
            or text(project.get('path_with_namespace')).casefold() != t.repository.casefold()
            or ('project_id' in p and (type(p['project_id']) is not int or p['project_id'] != project_id))):
        return None
    return project, project_id


def _apply_gitlab_merge_request(mr, project_id, extra) -> bool:
    if mr is None:
        return True
    mr_id, iid = mr.get('id'), mr.get('iid')
    sha = text(obj(mr.get('last_commit')).get('id'))
    if (type(mr_id) is not int or mr_id <= 0 or type(iid) is not int or iid <= 0
            or type(mr.get('target_project_id')) is not int or mr['target_project_id'] != project_id
            or not re.fullmatch(r'[0-9a-f]{40}', sha)):
        return False
    extra.update(mr_id=mr_id, iid=iid, sha=sha)
    return True


def _apply_gitlab_note(t, data, user, bot, project_id, mr, action, extra) -> bool:
    from ..automation_sources import contains_mention

    note_id = data.get('id')
    if (action != 'create' or data.get('system') or mr.get('state') != 'opened'
            or type(note_id) is not int or note_id <= 0
            or type(data.get('project_id')) is not int or data['project_id'] != project_id
            or type(data.get('noteable_id')) is not int or data['noteable_id'] != mr['id']):
        return False
    if t.mention and (
        bot or not text(user.get('username'))
        or '@' + text(user.get('username')).casefold() == t.mention.casefold()
        or not contains_mention(data.get('note'), t.mention)
    ):
        return False
    extra['note_id'] = note_id
    if t.mention:
        extra['mention'] = t.mention.casefold()
    return True


def _gitlab_event(t, p, data):
    event, action = text(p.get('object_kind')), text(data.get('action'))
    if event == 'note':
        event = {'MergeRequest': MR_NOTE_EVENT, 'Issue': 'note.issue'}.get(text(data.get('noteable_type')), '')
    if event != t.event:
        return None
    return event, action


def _gitlab_context_result(t, p, project, event, action, data, mr, extra):
    target = mr if mr is not None else data
    branch = text(p.get('ref') or target.get('ref') or target.get('source_branch')).removeprefix('refs/heads/')
    title = target.get('title') or obj(p.get('issue')).get('title') or (event + ' · ' + branch)
    body, url = data.get('note') or data.get('description'), data.get('url')
    item = t.repository + ':' + scalar(data.get('iid') or data.get('id') or p.get('after'))
    if mr is not None:
        item = t.repository + ':' + str(mr['iid'])
        url = f"{text(project.get('web_url'))}/-/merge_requests/{mr['iid']}"
        if event == MR_NOTE_EVENT:
            url += f"#note_{extra['note_id']}"
    status = text(target.get('status') or target.get('state'))
    return action, title, body, url, item, status, branch


def gitlab_extract(t, p):
    """Extract a GitLab webhook payload into a NormalizedEvent."""
    from ..automation_sources import EventActor, EventRef, NormalizedEvent, extract_event_mentions

    project_data = _gitlab_context_project(t, p)
    if project_data is None:
        return None
    project, project_id = project_data
    data = obj(p.get('object_attributes'))
    resolved = _gitlab_event(t, p, data)
    if resolved is None:
        return None
    event, action = resolved
    user = obj(p.get('user'))
    is_system = bool(data.get('system'))
    bot = bool(user.get('bot') or is_system)
    mr = obj(p.get('merge_request')) if event == MR_NOTE_EVENT else data if event == 'merge_request' else None
    extra = {'repository': t.repository, 'repository_id': project_id, 'sha': text(data.get('sha') or p.get('after'))}
    if not _apply_gitlab_merge_request(mr, project_id, extra):
        return None
    if event == MR_NOTE_EVENT and not _apply_gitlab_note(
        t, data, user, bot, project_id, mr, action, extra,
    ):
        return None
    action, title, body, url, item, status, branch = _gitlab_context_result(
        t, p, project, event, action, data, mr, extra,
    )
    target = mr if mr is not None else data
    text_fields: dict[str, str] = {}
    if text(title):
        text_fields['title'] = text(title)
    description = text(target.get('description') or data.get('description'))
    if description:
        text_fields['description'] = description
    note_text = text(data.get('note'))
    if note_text:
        text_fields['note'] = note_text
        text_fields['comment'] = note_text
    if text(body):
        text_fields['body'] = text(body)
    resource_type = (
        'note' if event.startswith('note.') else
        'merge_request' if event == 'merge_request' else
        'issue' if event == 'issue' else
        event
    )
    target_branch = text(target.get('target_branch')).removeprefix('refs/heads/')
    labels = _extract_gitlab_labels(p, target)
    paths = _extract_gitlab_paths(p)
    return NormalizedEvent(
        provider='gitlab',
        event_type=event,
        action=action,
        resource_type=resource_type,
        resource_id=text(item),
        url=text(url),
        actor=EventActor(
            username=text(user.get('username')),
            id=scalar(user.get('id')),
            is_bot=bool(user.get('bot')),
            is_system=is_system,
        ),
        text_fields=text_fields,
        mentions=extract_event_mentions(text_fields),
        labels=labels,
        state=status,
        ref=EventRef(branch=branch, target_branch=target_branch, sha=text(extra.get('sha')), paths=paths),
        payload=dict(p),
    )


def gitlab_context(t, p):
    project_data = _gitlab_context_project(t, p)
    if project_data is None:
        return None
    project, project_id = project_data
    data = obj(p.get('object_attributes'))
    resolved = _gitlab_event(t, p, data)
    if resolved is None:
        return None
    event, action = resolved
    user = obj(p.get('user'))
    bot = bool(user.get('bot') or data.get('system'))
    mr = obj(p.get('merge_request')) if event == MR_NOTE_EVENT else data if event == 'merge_request' else None
    extra = {'repository': t.repository, 'repository_id': project_id, 'sha': text(data.get('sha') or p.get('after'))}
    if not _apply_gitlab_merge_request(mr, project_id, extra):
        return None
    if event == MR_NOTE_EVENT and not _apply_gitlab_note(
        t, data, user, bot, project_id, mr, action, extra,
    ):
        return None
    result = _gitlab_context_result(t, p, project, event, action, data, mr, extra)
    target = mr if mr is not None else data
    text_fields: dict[str, str] = {}
    if text(result[1]):
        text_fields['title'] = text(result[1])
    description = text(target.get('description') or data.get('description'))
    if description:
        text_fields['description'] = description
    note_text = text(data.get('note'))
    if note_text:
        text_fields['note'] = note_text
        text_fields['comment'] = note_text
    if text(result[2]):
        text_fields['body'] = text(result[2])
    if text_fields:
        extra['text_fields'] = text_fields
    labels = _extract_gitlab_labels(p, target)
    if labels:
        extra['labels'] = list(labels)
    paths = _extract_gitlab_paths(p)
    if paths:
        extra['paths'] = list(paths)
    target_branch = text(target.get('target_branch')).removeprefix('refs/heads/')
    if target_branch:
        extra['target_branch'] = target_branch
    return event, *result, bot, extra


def youtrack_extract(t, p):
    """Extract a YouTrack issue.created or comment.created payload into a NormalizedEvent."""
    from ..automation_sources import EventActor, EventRef, NormalizedEvent, extract_event_mentions

    issue = obj(p.get('issue'))
    event = text(p.get('event'))
    if event not in {ISSUE_CREATED_EVENT, COMMENT_CREATED_EVENT} or not issue:
        return None
    if text(obj(issue.get('project')).get('id')) != t.project:
        return None
    if not isinstance(issue.get('id'), str) or not issue['id']:
        return None
    readable = text(issue.get('idReadable'))
    base = text(p.get('base_url')).rstrip('/')
    summary = text(issue.get('summary'))
    description = text(issue.get('description'))
    labels = _extract_youtrack_labels(issue)
    state = _extract_youtrack_state(issue)
    if event == COMMENT_CREATED_EVENT:
        comment = obj(p.get('comment'))
        comment_id = scalar(comment.get('id'))
        if not comment_id:
            return None
        comment_text = text(comment.get('text'))
        author = obj(comment.get('author'))
        text_fields: dict[str, str] = {}
        if summary:
            text_fields['title'] = summary
        if description:
            text_fields['description'] = description
        if comment_text:
            text_fields['comment'] = comment_text
            text_fields['body'] = comment_text
        url = f'{base}/issue/{readable}#focus=Comments-{comment_id}.0-0' if base and readable else ''
        return NormalizedEvent(
            provider='youtrack',
            event_type=COMMENT_CREATED_EVENT,
            action='create',
            resource_type='comment',
            resource_id=f"{issue['id']}:{comment_id}",
            url=url,
            actor=EventActor(
                username=text(author.get('login') or author.get('name')),
                id=scalar(author.get('id')),
                is_bot=bool(author.get('is_bot') or author.get('bot')),
                is_system=bool(author.get('is_system')),
            ),
            text_fields=text_fields,
            mentions=extract_event_mentions(text_fields),
            labels=labels,
            state=state,
            ref=EventRef(),
            payload=dict(p),
        )
    body = (summary.strip() + '\n' + description).strip()
    url = base + '/issue/' + readable if base and readable else ''
    reporter = obj(issue.get('reporter'))
    text_fields = {}
    if summary:
        text_fields['title'] = summary
    if description:
        text_fields['description'] = description
    if body:
        text_fields['body'] = body
    return NormalizedEvent(
        provider='youtrack',
        event_type=ISSUE_CREATED_EVENT,
        action='create',
        resource_type='issue',
        resource_id=issue['id'],
        url=url,
        actor=EventActor(
            username=text(reporter.get('login') or reporter.get('name')),
            id=scalar(reporter.get('id')),
            is_bot=bool(reporter.get('is_bot') or reporter.get('bot')),
            is_system=bool(reporter.get('is_system')),
        ),
        text_fields=text_fields,
        mentions=extract_event_mentions(text_fields),
        labels=labels,
        state=state,
        ref=EventRef(),
        payload=dict(p),
    )


def youtrack_context(t, p):
    env = youtrack_extract(t, p)
    if env is None or env.event_type != t.event:
        return None
    title = env.text_fields.get('title', '')
    body = env.text_fields.get('body', '')
    extra: dict[str, object] = {'project': t.project}
    if env.text_fields:
        extra['text_fields'] = dict(env.text_fields)
    if env.labels:
        extra['labels'] = list(env.labels)
    if env.state:
        extra['state'] = env.state
    if env.actor.username or env.actor.id or env.actor.is_bot or env.actor.is_system:
        extra['actor'] = env.actor.model_dump(mode='json')
    return env.event_type, title, body, env.url, env.resource_id, extra


def gitlab_example(t, endpoint):
    kind = t.event.split('.')[0]
    project_id = t.repository_id or 123
    content = ' '.join(filter(None, (t.text_starts_with, t.mention, t.text_contains))) or 'Example work'
    project = {'id': project_id, 'path_with_namespace': t.repository, 'web_url': f'{endpoint}/{t.repository}'}
    mr = {'id': 42, 'iid': 7, 'target_project_id': project_id, 'state': 'opened', 'title': 'Example MR',
          'source_branch': t.branch or 'main', 'target_branch': 'main', 'last_commit': {'id': 'a' * 40}}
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
                    noteable_type='MergeRequest' if t.event == MR_NOTE_EVENT else 'Issue')
        if t.event == MR_NOTE_EVENT:
            payload['merge_request'] = mr
    payload['object_attributes'] = data
    actor = 'example-developer' if t.mention.casefold() != '@example-developer' else 'other-developer'
    payload['user'] = {'username': actor, 'bot': t.sender_type == 'bot'}
    return payload


def youtrack_example(t):
    content = ' '.join(filter(None, (t.text_starts_with, t.mention, t.text_contains))) or 'Support request'
    issue = {
        'id': '2-123', 'idReadable': 'SUPPORT-123', 'project': {'id': t.project or '0-1'},
        'summary': content, 'description': content, 'created': 1, 'updated': 1,
    }
    if t.event == COMMENT_CREATED_EVENT:
        actor = 'example-user' if t.mention.casefold() != '@example-user' else 'other-user'
        return {
            'event': COMMENT_CREATED_EVENT, 'base_url': 'https://youtrack.example',
            'issue': issue,
            'comment': {'id': '4-1', 'text': content, 'author': {'login': actor, 'id': '1-1'}},
        }
    return {'event': ISSUE_CREATED_EVENT, 'base_url': 'https://youtrack.example', 'issue': issue}
