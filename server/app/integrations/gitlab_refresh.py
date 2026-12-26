"""Isolated host-Git transport for refreshing an owned merge request source branch.

The caller owns permission preflight, lifecycle, immutable evidence and
readback. This module prepares one ordinary two-parent merge in a fresh bare
repository and pushes only the source ref with an exact old-head lease.
"""

import asyncio
import base64
import os
import re
import signal
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from ..connector_errors import ConnectorError
from ..project_connections import installation_endpoint
from .accounts import GitLabConnection

REPOSITORY_GIT_CAPABILITY = 'repository.git'

_SHA = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')
_PROJECT_SEGMENT = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]*$')
_ACK_SUMMARY = re.compile(r'^([0-9a-f]{4,64})\.\.([0-9a-f]{4,64})$')
_FETCH_SOURCE_REF = 'refs/taskonaut-refresh/source'
_FETCH_TARGET_REF = 'refs/taskonaut-refresh/target'
_GIT_BINARY = 'git'

MAX_PROJECT_PATH = 512
MAX_BRANCH_NAME = 1024
MAX_GIT_OUTPUT_BYTES = 64 * 1024
MAX_REPOSITORY_BYTES = 256 * 1024 * 1024
COMMAND_TIMEOUT = 120.0
TOTAL_TIMEOUT = 300.0


class _Failure(Exception):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.message = message
        self.code = code


class _OutputBudgetExceeded(Exception):
    pass


def _invalid(message: str, code: str = 'invalid_request') -> ConnectorError:
    return ConnectorError(message, code=code, dispatched=False)


def _validated_project_path(project_path) -> None:
    if (not isinstance(project_path, str) or not project_path
            or len(project_path) > MAX_PROJECT_PATH or project_path != project_path.strip()
            or project_path.endswith('.git')):
        raise _invalid('Use a validated GitLab project path.')
    parts = project_path.split('/')
    if (len(parts) < 2 or any(_PROJECT_SEGMENT.fullmatch(part) is None or part in {'.', '..'}
                              for part in parts)):
        raise _invalid('Use a validated GitLab namespace/project path.')


def _validated_branch_name(branch, label: str) -> None:
    if (not isinstance(branch, str) or not branch or len(branch) > MAX_BRANCH_NAME
            or branch in {'@', 'HEAD'} or branch.startswith(('-', 'refs/', '/'))
            or branch.endswith(('/', '.'))
            or '//' in branch or '..' in branch or '@{' in branch
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in '~^:?*[\\'
                   for c in branch)):
        raise _invalid(f'Unsafe GitLab {label} branch name.')
    if any(not part or part in {'.', '..'} or part.startswith('.') or part.endswith('.lock')
           for part in branch.split('/')):
        raise _invalid(f'Unsafe GitLab {label} branch name.')


def _validated_commit_pair(source_sha, target_sha) -> None:
    for sha, label in ((source_sha, 'source'), (target_sha, 'target')):
        if not isinstance(sha, str) or _SHA.fullmatch(sha) is None:
            raise _invalid(f'Use an exact full GitLab {label} commit SHA.')
    if len(source_sha) != len(target_sha):
        raise _invalid('The refresh source and target commits use different object formats.')
    if source_sha == target_sha:
        raise _invalid('The refresh is a no-op; source and target heads are identical.', 'no_op')


def _validated_request(config, project_path, source_branch, target_branch, source_sha, target_sha):
    if not isinstance(config, GitLabConnection):
        raise _invalid('An authorized GitLab connection is required.')
    base_url, token = installation_endpoint({'base_url': config.base_url, 'token': config.token}, api_suffix='/api/v4')
    _validated_project_path(project_path)
    _validated_branch_name(source_branch, 'source')
    _validated_branch_name(target_branch, 'target')
    if source_branch == target_branch:
        raise _invalid('The refresh source and target branches must differ.')
    _validated_commit_pair(source_sha, target_sha)
    return token, _repository_url(base_url, project_path)



def _repository_url(base_url: str, project_path: str) -> str:
    parsed = urlsplit(base_url)
    project = '/'.join(quote(part, safe='') for part in project_path.split('/'))
    return urlunsplit(('https', parsed.netloc, f"{parsed.path.rstrip('/')}/{project}.git", '', ''))

def _authorization_header(token: str) -> str:
    encoded = base64.b64encode(f'oauth2:{token}'.encode()).decode('ascii')
    return 'Authorization: Basic ' + encoded


def _environment(root: Path, *, token: str | None = None) -> dict[str, str]:
    home = root / 'home'
    temp = root / 'tmp'
    home.mkdir(mode=0o700, exist_ok=True)
    temp.mkdir(mode=0o700, exist_ok=True)
    env = {
        'PATH': '/usr/local/bin:/usr/bin:/bin',
        'HOME': str(home),
        'TMPDIR': str(temp),
        'XDG_CONFIG_HOME': str(home / '.config'),
        'XDG_CACHE_HOME': str(home / '.cache'),
        'LANG': 'C.UTF-8',
        'LC_ALL': 'C.UTF-8',
        'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_TERMINAL_PROMPT': '0',
        'GIT_ASKPASS': '/bin/false',
        'GIT_ALLOW_PROTOCOL': 'https',
        'GIT_NO_REPLACE_OBJECTS': '1',
        'GIT_AUTHOR_NAME': 'Taskonaut',
        'GIT_AUTHOR_EMAIL': 'taskonaut@localhost',
        'GIT_COMMITTER_NAME': 'Taskonaut',
        'GIT_COMMITTER_EMAIL': 'taskonaut@localhost',
    }
    if token is not None:
        entries = (
            ('http.extraHeader', _authorization_header(token)),
            ('credential.helper', ''),
            ('core.askPass', '/bin/false'),
        )
        env['GIT_CONFIG_COUNT'] = str(len(entries))
        for index, (key, value) in enumerate(entries):
            env[f'GIT_CONFIG_KEY_{index}'] = key
            env[f'GIT_CONFIG_VALUE_{index}'] = value
    return env


def _safe_config(hooks: Path, arguments: list[str]) -> list[str]:
    return [
        '-c', f'core.hooksPath={hooks}',
        '-c', 'core.attributesFile=/dev/null',
        '-c', 'submodule.recurse=false',
        '-c', 'fetch.recurseSubmodules=false',
        '-c', 'commit.gpgSign=false',
        '-c', 'push.gpgSign=false',
        '-c', 'push.followTags=false',
        '-c', 'http.followRedirects=false',
        *arguments,
    ]


def _directory_size(root: Path) -> int:
    total = 0
    for directory, _, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                continue
    return total


def _ensure_budget(root: Path) -> None:
    if _directory_size(root) > MAX_REPOSITORY_BYTES:
        raise _Failure('Host Git workspace exceeded its data budget.', 'budget_exceeded')


def _remaining(deadline: float) -> float:
    remaining = min(COMMAND_TIMEOUT, deadline - time.monotonic())
    if remaining <= 0:
        raise _Failure('Host Git operation exceeded its time budget.', 'timeout')
    return remaining


async def _kill_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    try:
        await asyncio.wait_for(process.wait(), 5.0)
    except TimeoutError:
        pass


async def _read_stream(stream: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            return bytes(data)
        data.extend(chunk)
        if len(data) > limit:
            raise _OutputBudgetExceeded()


async def _monitor_git_size(process, size_dir: Path | None, size_limit: int | None, state: dict[str, bool]) -> None:
    if size_dir is None or size_limit is None:
        return
    while process.returncode is None:
        if _directory_size(size_dir) > size_limit:
            state["budget_exceeded"] = True
            await _kill_process(process)
            return
        await asyncio.sleep(0.05)


async def _collect_git_output(process) -> tuple[int, bytes, bytes]:
    limit = MAX_GIT_OUTPUT_BYTES
    out_task = asyncio.create_task(_read_stream(process.stdout, limit))
    err_task = asyncio.create_task(_read_stream(process.stderr, limit))
    try:
        out, err = await asyncio.gather(out_task, err_task)
        code = await process.wait()
        return code, out, err
    except BaseException:
        out_task.cancel()
        err_task.cancel()
        await asyncio.gather(out_task, err_task, return_exceptions=True)
        raise


async def _execute_git(
    arguments: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
    size_dir: Path | None = None, size_limit: int | None = None,
) -> tuple[int, bytes, bytes]:
    if timeout <= 0:
        raise _Failure('Host Git operation exceeded its time budget.', 'timeout')
    try:
        process = await asyncio.create_subprocess_exec(
            _GIT_BINARY, *arguments, cwd=str(cwd), env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError):
        raise _Failure('Host Git could not start.', 'git_unavailable') from None

    state = {"budget_exceeded": False}
    monitor_task = asyncio.create_task(_monitor_git_size(process, size_dir, size_limit, state))
    collect_task = asyncio.create_task(_collect_git_output(process))
    try:
        code, out, err = await asyncio.wait_for(asyncio.shield(collect_task), timeout)
    except TimeoutError:
        await _kill_process(process)
        collect_task.cancel()
        await asyncio.gather(collect_task, return_exceptions=True)
        raise _Failure('Host Git operation timed out.', 'timeout') from None
    except _OutputBudgetExceeded:
        await _kill_process(process)
        await asyncio.gather(collect_task, return_exceptions=True)
        raise _Failure('Host Git output exceeded its budget.', 'budget_exceeded') from None
    except BaseException:
        await _kill_process(process)
        collect_task.cancel()
        await asyncio.gather(collect_task, return_exceptions=True)
        raise
    finally:
        monitor_task.cancel()
        await asyncio.gather(monitor_task, return_exceptions=True)
    if state["budget_exceeded"]:
        raise _Failure('Host Git workspace exceeded its data budget.', 'budget_exceeded')
    return code, out, err


def _ascii(data: bytes) -> str | None:
    try:
        return data.decode('ascii').strip()
    except UnicodeDecodeError:
        return None


async def _git(
    root: Path, cwd: Path, hooks: Path, env: dict[str, str], deadline: float,
    arguments: list[str],
) -> tuple[int, bytes]:
    code, out, _ = await _execute_git(
        _safe_config(hooks, arguments), cwd=cwd, env=env, timeout=_remaining(deadline),
        size_dir=root, size_limit=MAX_REPOSITORY_BYTES,
    )
    _ensure_budget(root)
    return code, out


async def _resolve_oid(root: Path, env: dict[str, str], deadline: float, revision: str) -> str:
    code, out = await _git(
        root, root / REPOSITORY_GIT_CAPABILITY, root / 'hooks', env, deadline,
        ['rev-parse', '--verify', '--quiet', revision],
    )
    value = _ascii(out)
    if code != 0 or value is None or _SHA.fullmatch(value) is None:
        raise _Failure('Host Git could not resolve the refresh inputs.', 'git_failure')
    return value


async def _initialize_refresh_repository(root, template, hooks, repo, env, deadline, source_sha) -> None:
    object_format = 'sha256' if len(source_sha) == 64 else 'sha1'
    code, _ = await _git(
        root, root, hooks, env, deadline,
        ['init', '--bare', '--quiet', f'--template={template}',
         f'--object-format={object_format}', '--initial-branch=refresh', str(repo)],
    )
    if code != 0:
        raise _Failure('Host Git could not create a bare repository.', 'git_failure')


async def _fetch_refresh_refs(
    root, repo, hooks, local_env, network_env, deadline, url, source_branch, target_branch,
    source_sha, target_sha,
) -> None:
    code, _ = await _git(
        root, repo, hooks, network_env, deadline,
        ['fetch', '--quiet', '--no-tags', '--recurse-submodules=no', url,
         f'refs/heads/{source_branch}:{_FETCH_SOURCE_REF}',
         f'refs/heads/{target_branch}:{_FETCH_TARGET_REF}'],
    )
    if code != 0:
        raise _Failure('GitLab refresh fetch failed.', 'fetch_failed')
    if await _resolve_oid(root, local_env, deadline, f'{_FETCH_SOURCE_REF}^{{commit}}') != source_sha:
        raise _Failure('GitLab source branch head changed before refresh.', 'stale_source')
    if await _resolve_oid(root, local_env, deadline, f'{_FETCH_TARGET_REF}^{{commit}}') != target_sha:
        raise _Failure('GitLab target branch head changed before refresh.', 'stale_target')


async def _validate_refresh_merge_base(
    root, repo, hooks, local_env, deadline, source_sha, target_sha,
) -> None:
    code, out = await _git(
        root, repo, hooks, local_env, deadline, ['merge-base', '--all', source_sha, target_sha],
    )
    if code == 1 and not out.strip():
        raise _Failure('The source and target branches have unrelated histories.', 'unrelated_history')
    bases = _ascii(out)
    if code != 0 or bases is None:
        raise _Failure('Host Git could not determine a merge base.', 'git_failure')
    base_lines = bases.splitlines()
    if (len(base_lines) != 1 or _SHA.fullmatch(base_lines[0]) is None
            or len(base_lines[0]) != len(source_sha)):
        raise _Failure('The refresh requires exactly one merge base.', 'multiple_merge_bases')
    if base_lines[0] == source_sha:
        raise _Failure('The source branch is an ancestor of the target; nothing remains to deliver.', 'no_op')
    if base_lines[0] == target_sha:
        raise _Failure('The target branch is an ancestor of the source; there is nothing to refresh.', 'no_op')


async def _build_refresh_tree(
    root, repo, hooks, local_env, deadline, source_sha, target_sha,
) -> str:
    source_tree = await _resolve_oid(root, local_env, deadline, f'{source_sha}^{{tree}}')
    target_tree = await _resolve_oid(root, local_env, deadline, f'{target_sha}^{{tree}}')
    code, out = await _git(
        root, repo, hooks, local_env, deadline,
        ['merge-tree', '--write-tree', source_sha, target_sha],
    )
    if code == 1:
        raise _Failure('Refreshing the source branch would conflict with the target.', 'conflict')
    text = _ascii(out)
    tree = text.splitlines()[0] if code == 0 and text else ''
    if (code != 0 or _SHA.fullmatch(tree) is None or len(tree) != len(source_sha)
            or await _resolve_oid(root, local_env, deadline, f'{tree}^{{tree}}') != tree):
        raise _Failure('Host Git could not prepare a valid refresh merge.', 'merge_failed')
    if tree in {source_tree, target_tree}:
        raise _Failure('The refresh merge would not deliver a source change.', 'no_op')
    return tree


async def _create_refresh_commit(
    root, repo, hooks, local_env, deadline, source_sha, target_sha, tree,
) -> str:
    code, out = await _git(
        root, repo, hooks, local_env, deadline,
        ['commit-tree', tree, '-p', source_sha, '-p', target_sha,
         '-m', 'Refresh source branch from its target'],
    )
    commit = _ascii(out)
    if (code != 0 or commit is None or _SHA.fullmatch(commit) is None
            or len(commit) != len(source_sha) or commit in {source_sha, target_sha}):
        raise _Failure('Host Git could not create the refresh merge commit.', 'merge_failed')
    code, out = await _git(
        root, repo, hooks, local_env, deadline, ['rev-list', '--parents', '-n', '1', commit],
    )
    parents = _ascii(out)
    if code != 0 or parents is None or parents.split() != [commit, source_sha, target_sha]:
        raise _Failure('Host Git did not create the exact two-parent merge.', 'merge_failed')
    if await _resolve_oid(root, local_env, deadline, f'{commit}^{{tree}}') != tree:
        raise _Failure('Host Git created a merge with another tree.', 'merge_failed')
    return commit


async def _prepare_merge(
    root: Path, *, url: str, token: str, source_branch: str, target_branch: str,
    source_sha: str, target_sha: str, deadline: float,
) -> tuple[str, str]:
    template = root / 'template'
    hooks = root / 'hooks'
    repo = root / REPOSITORY_GIT_CAPABILITY
    template.mkdir(mode=0o700)
    hooks.mkdir(mode=0o700)
    repo.mkdir(mode=0o700)
    local_env = _environment(root)
    network_env = _environment(root, token=token)
    await _initialize_refresh_repository(root, template, hooks, repo, local_env, deadline, source_sha)
    await _fetch_refresh_refs(
        root, repo, hooks, local_env, network_env, deadline, url,
        source_branch, target_branch, source_sha, target_sha,
    )
    await _validate_refresh_merge_base(root, repo, hooks, local_env, deadline, source_sha, target_sha)
    tree = await _build_refresh_tree(root, repo, hooks, local_env, deadline, source_sha, target_sha)
    commit = await _create_refresh_commit(
        root, repo, hooks, local_env, deadline, source_sha, target_sha, tree,
    )
    return commit, tree


def _parse_push_statuses(output: bytes) -> list[list[str]] | None:
    try:
        text = output.decode('utf-8')
    except UnicodeDecodeError:
        return None
    statuses = []
    for line in text.splitlines():
        if '\t' not in line:
            continue
        parts = line.split('\t')
        if len(parts[0]) == 1 and parts[0] in ' +-=*!':
            if len(parts) < 3:
                return None
            statuses.append(parts)
    return statuses


def _push_acknowledged(output: bytes, commit: str, old_sha: str, source_branch: str) -> bool:
    statuses = _parse_push_statuses(output)
    if statuses is None or len(statuses) != 1:
        return False
    flag, refspec, summary = statuses[0][:3]
    if flag != ' ' or ':' not in refspec:
        return False
    source, destination = refspec.rsplit(':', 1)
    if source != commit or destination != f'refs/heads/{source_branch}':
        return False
    match = _ACK_SUMMARY.fullmatch(summary.strip())
    if match is None:
        return False
    old_short, new_short = match.groups()
    return (old_short != new_short and old_sha.startswith(old_short)
            and commit.startswith(new_short))


async def _push_source(
    root: Path, *, url: str, token: str, source_branch: str, source_sha: str,
    commit: str, deadline: float,
) -> None:
    repo = root / REPOSITORY_GIT_CAPABILITY
    code, out = await _git(
        root, repo, root / 'hooks', _environment(root, token=token), deadline,
        ['push', '--porcelain', '--no-verify', '--recurse-submodules=no',
         f'--force-with-lease=refs/heads/{source_branch}:{source_sha}',
         url, f'{commit}:refs/heads/{source_branch}'],
    )
    if code != 0 or not _push_acknowledged(out, commit, source_sha, source_branch):
        raise _Failure('The refresh push was not convincingly acknowledged.', 'push_unacknowledged')


async def refresh_source(
    config: GitLabConnection, *, project_path: str, source_branch: str,
    target_branch: str, source_sha: str, target_sha: str,
    authorize: Callable[[], Awaitable[None]], claim: Callable[[str, str], Awaitable[None]],
) -> tuple[str, str]:
    """Refresh one owned source branch with an ordinary merge of target.

    Only the source ref is pushed, guarded by an exact old source head lease.
    Failures at or after the durable dispatch claim are reported as dispatched
    and unverified; this function never retries a push.
    """
    token, url = _validated_request(
        config, project_path, source_branch, target_branch, source_sha, target_sha,
    )
    authorization = await authorize()
    if authorization is False:
        raise _invalid('The refresh is not authorized.', 'not_authorized')
    deadline = time.monotonic() + TOTAL_TIMEOUT
    try:
        workspace = tempfile.TemporaryDirectory(prefix='taskonaut-git-refresh-')
    except OSError:
        raise ConnectorError(
            'Host Git refresh workspace is unavailable.', code='git_unavailable', dispatched=False,
        ) from None
    with workspace as directory:
        root = Path(directory)
        try:
            commit, tree = await _prepare_merge(
                root, url=url, token=token, source_branch=source_branch,
                target_branch=target_branch, source_sha=source_sha,
                target_sha=target_sha, deadline=deadline,
            )
        except _Failure as error:
            raise ConnectorError(error.message, code=error.code, dispatched=False) from None
        except Exception:  # noqa: BLE001 - provider failures share one sanitized refusal
            raise ConnectorError(
                'Host Git refresh preparation failed.', code='git_failure', dispatched=False,
            ) from None
        try:
            await claim(commit, tree)
        except Exception as error:  # noqa: BLE001 - a denied or failed claim must stop the push
            if isinstance(error, ConnectorError) and error.dispatched is False:
                from .gitlab import REFRESH_REFUSALS

                code = (error.code if isinstance(error.code, str)
                        and error.code in REFRESH_REFUSALS else 'provider_error')
                raise ConnectorError(
                    'The refresh was refused before dispatch.', code=code, dispatched=False,
                ) from None
            raise ConnectorError(
                'The refresh dispatch claim was not confirmed.', code='claim_failed', dispatched=True,
            ) from None
        try:
            await _push_source(
                root, url=url, token=token, source_branch=source_branch,
                source_sha=source_sha, commit=commit, deadline=deadline,
            )
        except Exception:  # noqa: BLE001 - any post-claim failure is unverified
            raise ConnectorError(
                'The refresh push outcome is unverified; inspect the source branch before retrying.',
                code='outcome_unknown', dispatched=True,
            ) from None
        return commit, tree
