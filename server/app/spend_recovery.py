"""Recover orphaned costs from exact gateway receipts, outside inference."""
import asyncio
import base64
from collections.abc import Mapping
from datetime import datetime, timedelta, UTC
from decimal import Decimal
import hashlib
import json
import logging
from .database import INTEGRITY_ERRORS
from typing import TYPE_CHECKING

import httpx

from .db import database, now
from .spend import money

if TYPE_CHECKING:
    from .config import Settings
    from .spend import Spend

log = logging.getLogger(__name__)
BATCH_SIZE = 16
POLL_SECONDS = 5
REQUEST_TIMEOUT = 10
MAX_RECEIPT_BYTES = 256 * 1024
MAX_RECEIPT_ID_LENGTH = 4096
# The prefix and full unpadded SHA-256 fit PostgreSQL's 63-byte application_name.
RECEIPT_OWNER_PREFIX = "taskonaut-receipts:"


class ReceiptError(ValueError):
    """A fixed, safe reason; upstream exception bodies may contain secrets."""


def receipt_recovery_configured(settings: Settings) -> bool:
    return bool(settings.litellm_spend_recovery_enabled and settings.litellm_spend_recovery_base)


def receipt_scope_fingerprint(gateway_scope: str, key_hash: str) -> str:
    if not gateway_scope or not key_hash:
        return ""
    digest = hashlib.sha256(f"{gateway_scope}\0{key_hash}".encode()).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def spend_receipt_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT, limits=httpx.Limits(max_connections=1), trust_env=False)


async def lookup_receipt(
    client: httpx.AsyncClient, base: str, key: str, *, request_id: str, key_hash: str, created_at: str,
) -> object:
    if not base:
        raise ReceiptError("receipt_origin_unconfigured")
    created = datetime.fromisoformat(created_at)
    if created.tzinfo is None:
        raise ReceiptError("invalid_receipt")
    # v2 requires a UTC date window even for an exact request ID.
    start = (created.astimezone(UTC) - timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
    end = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
    async with asyncio.timeout(REQUEST_TIMEOUT):
        async with client.stream(
            "GET", base + "/spend/logs/v2",
            params={"request_id": request_id, "api_key": key_hash, "start_date": start,
                    "end_date": end, "page": 1, "page_size": 2},
            headers={"Authorization": "Bearer " + key}, follow_redirects=False,
        ) as response:
            if response.status_code in {401, 403}:
                raise ReceiptError("receipt_access_denied")
            if response.status_code != 200:
                raise ReceiptError("gateway_unavailable")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_RECEIPT_BYTES:
                    raise ReceiptError("oversized_receipt")
                data.extend(chunk)
    return json.loads(data, parse_float=Decimal)


def receipt_record(value: object, row: Mapping[str, object]) -> dict:
    if not isinstance(value, dict) or value.get('total_is_capped') is not False:
        raise ReceiptError('incomplete_receipts')
    total, size, pages = (value.get(key) for key in ('total', 'page_size', 'total_pages'))
    records = value.get('data')
    if (type(total) is not int or type(size) is not int or type(pages) is not int
            or total < 0 or size < 1 or value.get('page') != 1
            or pages != (total + size - 1) // size
            or not isinstance(records, list) or len(records) != total):
        raise ReceiptError('incomplete_receipts')
    if total == 0:
        raise ReceiptError('not_found')
    if total != 1 or not isinstance(records[0], dict):
        raise ReceiptError('ambiguous_receipts')
    return receipt_identity(records[0], row)


def receipt_identity(item: object, row: Mapping[str, object]) -> dict:
    if not isinstance(item, dict):
        raise ReceiptError('invalid_receipt')
    identifier = item.get('request_id')
    # Responses gateway IDs can include a provider/model routing envelope and
    # exceed 200 characters. They remain opaque identities, not model content.
    if not isinstance(identifier, str) or not identifier or len(identifier) > MAX_RECEIPT_ID_LENGTH:
        raise ReceiptError('invalid_receipt')
    if item.get('api_key') != row['key_hash']:
        raise ReceiptError('scope_mismatch')
    metadata = item.get('metadata')
    if metadata is None:
        metadata = {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            raise ReceiptError('invalid_receipt') from None
    if not isinstance(metadata, dict):
        raise ReceiptError('invalid_receipt')
    nested = metadata.get('spend_logs_metadata')
    if nested is None:
        nested = {}
    if not isinstance(nested, dict):
        raise ReceiptError('invalid_receipt')
    calls = (item.get('litellm_call_id'), metadata.get('litellm_call_id'))
    # The gateway-issued request identifier on current spend rows. Retired
    # pre-rename metadata is owned by the protected financial import and is
    # never consulted by this runtime reconciler.
    request_ids = (metadata.get('taskonaut_request_id'), nested.get('taskonaut_request_id'))
    allowed = {row['id'], row['gateway_id']}
    if not row['gateway_id'] and row['id'] in request_ids and item.get('status') == 'failure':
        allowed.add(identifier)
    if (any(value is not None and (not isinstance(value, str) or not value or value not in allowed) for value in calls)
            or any(value is not None and value != row['id'] for value in request_ids)
            or row['id'] not in (identifier, *calls, *request_ids)):
        raise ReceiptError('conflicting_identifiers')
    return {**item, 'metadata': metadata}


def _verified_zero_failure(item: Mapping[str, object]) -> bool:
    if item.get('status') != 'failure':
        return False
    for field in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
        value = item.get(field)
        if value is not None and (type(value) is not int or value != 0):
            return False
    metadata = item.get('metadata')
    if not isinstance(metadata, dict):
        return False
    error = metadata.get('error_information')
    return isinstance(error, dict) and bool(error.get('error_class') or error.get('error_code'))


def receipt(value: object, row: Mapping[str, object]) -> tuple[str, str]:
    item = receipt_record(value, row)
    identifier = item['request_id']
    cost = money(item.get('spend'))
    if cost is None or item.get('status') not in {'success', 'failure'}:
        raise ReceiptError('invalid_receipt')
    # LiteLLM's spend column defaults to zero when pricing was unavailable.
    # Only a gateway-confirmed failure with zero tokens and error metadata
    # proves no charge occurred; other zero amounts stay unverified.
    if Decimal(cost) == 0:
        if _verified_zero_failure(item):
            return identifier, '0'
        raise ReceiptError('unverified_zero')
    return identifier, cost


class SpendRecovery:
    def __init__(self, spend: Spend) -> None:
        self.spend = spend
        self.task: asyncio.Task[None] | None = None

    def scope_matches(self, row: Mapping[str, object]) -> bool:
        return bool(receipt_recovery_configured(self.spend.settings)
                    and self.spend.key_hash and self.spend.gateway_scope
                    and row['key_hash'] == self.spend.key_hash
                    and row['gateway_scope'] == self.spend.gateway_scope)

    def defer(self, row: Mapping[str, object], reason: str) -> None:
        attempts = int(row['cost_recovery_attempts']) + 1
        retry_at = (datetime.now(UTC) + timedelta(seconds=min(3600, 60 * 2 ** min(attempts - 1, 6)))).isoformat()
        self.spend.store.execute('''UPDATE model_requests SET cost_next_attempt_at=?,
            cost_recovery_attempts=cost_recovery_attempts+1,cost_recovery_error=?
            WHERE id=? AND cost IS NULL AND key_hash=? AND gateway_scope=?''',
            (retry_at, reason, row['id'], row['key_hash'], row['gateway_scope']))

    async def process(self, client: httpx.AsyncClient, row: Mapping[str, object]) -> None:
        if row['cost'] is not None or row['status'] == 'pending' or not self.scope_matches(row):
            return
        settings = self.spend.settings
        base, key = settings.litellm_spend_recovery_base, settings.litellm_api_key
        try:
            value = await lookup_receipt(
                client, base, key, request_id=str(row['id']),
                key_hash=str(row['key_hash']), created_at=str(row['created_at']),
            )
            identifier, cost = receipt(value, row)
            # Settings or response accounting may have changed while awaiting I/O.
            current = self.spend.settings
            if (not self.scope_matches(row)
                    or (current.litellm_spend_recovery_base, current.litellm_api_key) != (base, key)):
                return
            await database(self.spend.settle_receipt, str(row['id']), str(row['key_hash']), str(row['gateway_scope']), identifier, cost)
        except asyncio.CancelledError:
            raise
        except ReceiptError as exc:
            await database(self.defer, row, str(exc))
        except INTEGRITY_ERRORS:
            await database(self.defer, row, 'receipt_already_used')
        except (httpx.HTTPError, TimeoutError):
            await database(self.defer, row, 'gateway_unavailable')
        except (ValueError, TypeError, RecursionError):
            await database(self.defer, row, 'invalid_receipt')

    async def poll(self, client: httpx.AsyncClient) -> None:
        if not receipt_recovery_configured(self.spend.settings) or not self.spend.key_hash or not self.spend.gateway_scope:
            return
        rows = await database(self.spend.store.rows, '''SELECT * FROM model_requests
            WHERE cost IS NULL AND status!='pending' AND key_hash=? AND gateway_scope=?
                AND cost_next_attempt_at!='' AND cost_next_attempt_at<=?
            ORDER BY cost_next_attempt_at,id LIMIT ?''',
            (self.spend.key_hash, self.spend.gateway_scope, now(), BATCH_SIZE))
        for row in rows:
            await self.process(client, row)
            await asyncio.sleep(0.05)
        if rows:
            await self.spend.checkpoints.flush()

    def start(self) -> None:
        if self.task is None and receipt_recovery_configured(self.spend.settings):
            self.task = asyncio.create_task(self.watch())

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def watch(self) -> None:
        async with spend_receipt_client() as client:
            while True:
                try:
                    await self.poll(client)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning('Cost receipt recovery paused (%s)', type(exc).__name__)
                await asyncio.sleep(POLL_SECONDS)
