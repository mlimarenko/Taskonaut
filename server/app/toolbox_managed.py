import asyncio
import json
import math
import os
import re
import tempfile
from collections.abc import Awaitable, Callable

from app.connector_errors import ConnectorError
from app.toolbox_catalog import POSTGRES, profiles
from app.toolbox_models import (
    LocalSource,
    ManagedSource,
    PostgresSource,
    Query,
    Relation,
    RemoteTool,
)
from app.toolbox_profiles import SQL, Profile, Read

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\Z", re.ASCII)
_MAX_BYTES = 1024 * 1024
_TIMEOUT = 20


def _fail(message):
    return ConnectorError(message, code='invalid_request', dispatched=False)


def _identifier(value, quote='"'):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise _fail('Invalid database identifier')
    return quote + value + (']' if quote == '[' else quote)


def binary_path() -> str | None:
    path = os.environ.get('TASKONAUT_TOOLBOX_BINARY', '')
    if not os.path.isabs(path) or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None
    return path


def _write_config(path, source, tool, environment, account):
    with open(path, 'x', encoding='utf-8') as config:
        os.chmod(path, 0o600)
        config.write(json.dumps(source) + '\n---\n' + json.dumps(tool))
    if account:
        key_path = os.path.join(environment["HOME"], "account.json")
        with open(key_path, "x", encoding="utf-8") as key:
            os.chmod(key_path, 0o600)
            json.dump(account, key)
        environment["GOOGLE_APPLICATION_CREDENTIALS"] = key_path


def profile(source: LocalSource) -> Profile:
    return POSTGRES if isinstance(source, PostgresSource) else profiles()[source.engine]


def dialect(source: LocalSource) -> SQL:
    sql = profile(source).sql
    if not sql:
        raise _fail('This source only supports predefined reads.')
    return sql


def _google_account(secret: str) -> dict[str, str]:
    # Never accept external account providers, credential executables or custom token endpoints.
    try:
        data = json.loads(secret)
        if (isinstance(data, dict) and data.get("type") == "service_account"
                and data.get("token_uri") == "https://oauth2.googleapis.com/token"
                and re.fullmatch(r"[a-zA-Z0-9._-]+@[a-zA-Z0-9.-]+\.gserviceaccount\.com", data["client_email"])
                and data["private_key"].startswith("-----BEGIN PRIVATE KEY-----")):
            return {k: data[k] for k in ("type", "token_uri", "client_email", "private_key")}
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    raise _fail("Provide a Google service account key.")


def sql_tool(source: LocalSource) -> RemoteTool:
    driver = profile(source)
    if not driver.execute_tool:
        raise _fail("This source does not support SQL.")
    scope = "queries and DML, not schema changes" if driver.execute_tool == "spanner-execute-sql" else "SQL"
    return RemoteTool(
        name="execute_sql", read_only=False,
        description=f"Execute {scope} on {driver.label} with the connected account's permissions. "
                    "Send one statement per call. Changes can take effect even if the response is lost.",
        input_schema={"type": "object", "properties": {"sql": {"type": "string", "minLength": 1}},
                      "required": ["sql"], "additionalProperties": False},
    )


async def execute_sql(
    source: LocalSource, arguments: dict, *, before_call: Callable[[], Awaitable[None]] | None = None,
) -> list[dict]:
    statement = arguments.get("sql")
    if (arguments.keys() != {"sql"} or not isinstance(statement, str) or not statement.strip()
            or "\x00" in statement or len(statement.encode()) > _MAX_BYTES):
        raise _fail("Provide a non-empty SQL statement.")
    tool = profile(source).execute_tool
    if not tool:
        raise _fail("This source does not support SQL.")
    if tool == "bigquery-execute-sql":
        arguments = {**arguments, "dry_run": False}
    config: dict = {"type": tool}
    if tool == "oracle-execute-sql":
        # Oracle defaults to a read-only transaction independently of the MCP annotation.
        config["readOnly"] = False
    return await _execute(source, config, arguments, before_call=before_call)


async def _execute(
    source: LocalSource, tool: dict, arguments: dict, *, require_rows: bool = False,
    before_call: Callable[[], Awaitable[None]] | None = None,
) -> list[dict]:
    binary = binary_path()
    if not binary:
        raise _fail('TASKONAUT_TOOLBOX_BINARY must name an absolute executable Toolbox binary')
    driver = profile(source)
    if isinstance(source, PostgresSource):
        options = {f.key: str(getattr(source, f.key)) for f in driver.fields}
        secret = source.password.get_secret_value()
    else:
        options, secret = source.options, source.credential.get_secret_value()
    if '${' in secret or '\x00' in secret:
        raise _fail('Invalid source credential')
    try:
        config_source = {**driver.configure(options, secret), 'kind': 'source', 'name': 'db'}
    except (ValueError, KeyError, TypeError):
        raise _fail('Invalid source configuration') from None
    execute = tool["type"] == driver.execute_tool
    if execute:
        if config_source["type"] == "postgres":
            config_source["queryParams"].pop("default_transaction_read_only")
        elif config_source["type"] == "cockroachdb":
            config_source.update(readOnlyMode=False, enableWriteMode=True, maxRowLimit=0)
        elif config_source["type"] == "yugabytedb":
            config_source["type"] = "postgres"
        elif config_source["type"] == "bigquery":
            # Zero restores Toolbox's default truncation at 50 rows. Bound the encoded result instead.
            config_source.update(readOnly=False, maxQueryResultRows=-1)
            config_source.pop("allowedDatasets", None)
        elif driver.google and "readOnly" in config_source:
            config_source["readOnly"] = False
    name = "execute_sql" if execute else "read"
    config_tool = {
        **tool, 'kind': 'tool', 'name': name, 'source': 'db', 'description': name,
        'annotations': {'readOnlyHint': not execute},
    }
    process = None
    dispatched = authorizing = False
    try:
        with tempfile.TemporaryDirectory(prefix='taskonaut-toolbox-') as directory:
            path = os.path.join(directory, 'tools.yaml')
            environment = {'PATH': '/usr/bin:/bin', 'HOME': directory}
            account = _google_account(secret) if driver.google else None
            await asyncio.to_thread(_write_config, path, config_source, config_tool, environment, account)
            async with asyncio.timeout(_TIMEOUT):
                process = await asyncio.create_subprocess_exec(binary, '--stdio', '--config', path,
                    '--disable-version-check', '--log-level', 'ERROR',
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, env=environment,
                    limit=_MAX_BYTES + 1)
                stdin, stdout = process.stdin, process.stdout
                assert stdin is not None and stdout is not None

                async def send(payload):
                    stdin.write((json.dumps(payload, allow_nan=False) + '\n').encode())
                    await stdin.drain()

                async def receive(expected):
                    while True:
                        line = await stdout.readline()
                        if not line or len(line) > _MAX_BYTES:
                            raise ValueError('invalid Toolbox response')
                        message = json.loads(line)
                        if message.get('id') == expected:
                            if 'error' in message:
                                raise ValueError('Toolbox rejected request')
                            return message['result']

                await send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                    'protocolVersion': '2025-03-26', 'capabilities': {},
                    'clientInfo': {'name': 'taskonaut', 'version': '1'}}})
                await receive(1)
                await send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
                if before_call:
                    authorizing = True
                    await before_call()
                    authorizing = False
                dispatched = True
                await send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                            'params': {'name': name, 'arguments': arguments}})
                result = await receive(2)
                if result.get('isError'):
                    if execute and "SQLSTATE 42501" in str(result.get("content")):
                        raise ConnectorError(
                            "The database reported insufficient privileges (SQLSTATE 42501). "
                            "Check the account and any changes before retrying.",
                            code="access_denied", dispatched=True,
                        )
                    raise ValueError('Toolbox query failed')
                content = result['content']
                if not isinstance(content, list) or any(item.get('type') != 'text' for item in content):
                    raise ValueError('Unexpected Toolbox result')
                rows = []
                for item in content:
                    try:
                        value = json.loads(item['text'])
                    except json.JSONDecodeError:
                        if require_rows:
                            raise
                        value = item['text']
                    if require_rows and not isinstance(value, dict):
                        raise ValueError('Unexpected Toolbox rows')
                    rows.append(value if isinstance(value, dict) else {"value": value})
                return rows
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, TimeoutError, asyncio.LimitOverrunError):
        if authorizing:
            raise
        message = ("Toolbox did not confirm SQL execution. Check the database before retrying."
                   if execute and dispatched else "Toolbox request failed. Check source settings and permissions.")
        raise ConnectorError(message, code="provider_error", dispatched=dispatched) from None
    finally:
        if process and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


def read_tool(read: Read) -> RemoteTool:
    return RemoteTool(name=read.name, description=read.description, input_schema={
        "type": "object", "properties": {}, "required": [], "additionalProperties": False,
    })


async def read_rows(source: ManagedSource, name: str, arguments: dict, *, probe: bool = False) -> list[dict]:
    driver = profile(source)
    read = driver.probe if probe and driver.probe else next((r for r in driver.reads if r.name == name), None)
    if arguments or not read:
        raise _fail("Select a predefined read without extra arguments.")
    try:
        tool, params = read.tool(source.options), read.arguments(source.options)
    except (ValueError, KeyError, TypeError):
        raise _fail("Invalid read settings.") from None
    rows = await _execute(source, tool, params)
    if len(rows) > 100:
        raise _fail("Select a smaller result set.")
    return rows


async def _run(source: LocalSource, statement, parameters, arguments):
    return await _execute(source, {
        "type": dialect(source).tool, "statement": statement, "parameters": parameters,
    }, arguments, require_rows=True)


async def relations(source: LocalSource) -> list[Relation]:
    sql = dialect(source)
    parameters, arguments = [], {}
    if isinstance(source, ManagedSource) and (option := sql.metadata_option):
        parameters.append({'name': option, 'type': 'string', 'description': 'Selected database'})
        arguments[option] = source.options[option]
    rows = await _run(source, sql.metadata, parameters, arguments)
    if len(rows) >= 10000:
        raise ConnectorError('Database metadata exceeds size limit', code='provider_error')
    result = {}
    for raw in rows:
        row = {key.lower(): value for key, value in raw.items()}
        schema, table, column = row.get('table_schema'), row.get('table_name'), row.get('column_name')
        if all(isinstance(v, str) and _IDENTIFIER.fullmatch(v) for v in (schema, table, column)):
            result.setdefault((schema, table), []).append(column)
    return [Relation(schema_name=schema, table=table, columns=columns)
            for (schema, table), columns in result.items()]


async def query(source: LocalSource, tool: Query, arguments: dict[str, object]) -> list[dict[str, object]]:
    sql = dialect(source)
    schema, table = _identifier(tool.schema_name, sql.quote), _identifier(tool.table, sql.quote)
    columns = [_identifier(c, sql.quote) for c in tool.columns]
    names = [p.name for p in tool.parameters]
    if set(arguments) != set(names):
        raise _fail('Query arguments do not match parameters')
    conditions, params = [], []
    for i, p in enumerate(tool.parameters, 1):
        _identifier(p.name)
        column = _identifier(p.column, sql.quote)
        value = arguments[p.name]
        valid = ((p.type == 'string' and isinstance(value, str) and '\0' not in value and len(value.encode()) <= 4096) or
                 (p.type == 'integer' and type(value) is int and -(2**63) <= value < 2**63) or
                 (p.type == 'boolean' and type(value) is bool) or
                 (p.type == 'float' and isinstance(value, (float, int)) and not isinstance(value, bool)
                  and abs(value) <= 1e308 and math.isfinite(value)))
        if not valid:
            raise _fail('Invalid query argument')
        conditions.append(f'{column} = {sql.placeholder(i, p.name, p.type)}')
        params.append({'name': p.name, 'type': p.type, 'description': 'Equality value'})
    available = await relations(source)
    relation = next((r for r in available if r.schema_name == tool.schema_name and r.table == tool.table), None)
    if relation is None or not set(tool.columns + [p.column for p in tool.parameters]).issubset(relation.columns):
        raise _fail('Unknown table or column')
    prefix = 'SELECT TOP 100' if sql.limit == 'top' else 'SELECT'
    target = f"{schema}.{table}" if sql.qualified else table
    statement = f'{prefix} {", ".join(columns)} FROM {target}'
    if conditions:
        statement += ' WHERE ' + ' AND '.join(conditions)
    suffix = {'limit': ' LIMIT 100', 'top': '', 'fetch': ' FETCH FIRST 100 ROWS ONLY'}[sql.limit]
    rows = await _run(source, statement + suffix, params, arguments)
    if len(rows) > 100 or len(json.dumps(rows, ensure_ascii=False).encode()) > _MAX_BYTES:
        raise ConnectorError('Database result exceeds size limit', code='provider_error')
    return rows
