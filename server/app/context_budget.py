"""Check final model requests before inference, independently of generation caps."""
import asyncio
import hashlib
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.activity_text import public_text
from app.broker_failure import provider_error, request_ids, safe_error

from .model_selection import gateway_model

if TYPE_CHECKING:
    from .context_contracts import ContextLimits


class ModelContextLimits(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    context_window: int = Field(gt=0)
    max_input_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    default_output_tokens: int | None = Field(default=None, gt=0)

    @model_validator(mode='after')
    def valid_default(self):
        if self.default_output_tokens and self.default_output_tokens > self.max_output_tokens:
            raise ValueError('default_output_tokens exceeds max_output_tokens')
        return self


class ContextPressure(HTTPException):
    def __init__(self, budget):
        self.budget = budget
        super().__init__(409, {
            'code': 'context_compaction_required',
            'message': 'The next request needs context compaction before inference.',
            **budget,
        }, headers={'X-Taskonaut-Context': 'compact'})


def provider_context_rejection(status, raw):
    """Only a structured, definite pre-generation context rejection can recover."""
    if status not in {400, 413}:
        return False
    try:
        error = json.loads(raw)['error']
        return error.get('code') in {'context_length_exceeded', 'prompt_too_long', 'input_too_long'} or error.get('type') == 'context_length_exceeded'
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def positive(value):
    return value if type(value) is int and value > 0 else None


def counting_input(payload):
    """Count a conservative serialization, including all tools and opaque items.

    Keep images as images for the gateway counter. Never count a URL as its
    image's token cost, fetch external URLs here, or translate the inference wire.
    """
    images = []

    def visit_content(value):
        return [visit_block(item) for item in value] if isinstance(value, list) else value

    def visit_block(value):
        if not isinstance(value, dict):
            return value
        kind = value.get('type')
        if kind in {'image_url', 'input_image', 'image'}:
            if kind == 'image':
                source = value.get('source', {})
                url = (f"data:{source.get('media_type')};base64,{source.get('data')}"
                       if source.get('type') == 'base64' else source.get('url'))
                item = {'url': url}
            else:
                item = value.get('image_url')
                if isinstance(item, str):
                    item = {'url': item, 'detail': value.get('detail', 'auto')}
            if not isinstance(item, dict) or not isinstance(item.get('url'), str):
                raise HTTPException(422, 'Cannot count the image in this request.')
            images.append({'type': 'image_url', 'image_url': item})
            return '[image counted separately]'
        if kind in {'input_audio', 'audio', 'input_file', 'file', 'video', 'video_url'}:
            raise HTTPException(422, 'This media type needs a supported token counter before inference.')
        if kind == 'tool_result' and 'content' in value:
            return {**value, 'content': visit_content(value['content'])}
        return value

    def visit_item(value, *, responses=False):
        if not isinstance(value, dict):
            return value
        kind = value.get('type', 'message')
        if responses and kind in {'function_call_output', 'custom_tool_call_output'} and 'output' in value:
            return {**value, 'output': visit_content(value['output'])}
        if kind in {'message', 'input_message', 'output_message'} and 'content' in value:
            return {**value, 'content': visit_content(value['content'])}
        return value

    fields = {key: payload[key] for key in ('messages', 'input', 'system', 'instructions',
        'tools', 'tool_choice', 'response_format', 'text') if key in payload}
    try:
        # Only protocol content positions contain media. Tool arguments and
        # schemas can have arbitrary keys named input, content, or output.
        for key in ('messages', 'input'):
            if isinstance(fields.get(key), list):
                fields[key] = [visit_item(value, responses=key == 'input') for value in fields[key]]
        if 'system' in fields:
            fields['system'] = visit_content(fields['system'])
        serialized = json.dumps(fields, ensure_ascii=False, separators=(',', ':'))
        byte_count = len(serialized.encode())
    except (ValueError, TypeError, UnicodeError, AttributeError, RecursionError):
        raise HTTPException(422, 'The request cannot be represented for token counting.') from None
    content = [{'type': 'text', 'text': serialized}, *images]
    return [{'role': 'user', 'content': content}], byte_count, bool(images)


@dataclass(frozen=True)
class InputAllocation:
    input_budget: int
    output_tokens: int
    context_window: int


@dataclass(frozen=True)
class Budget:
    input_tokens: int
    input_budget: int
    output_tokens: int
    context_window: int
    method: str

    def public(self):
        return vars(self)


class ContextBudget:
    def __init__(self, settings):
        self.settings = settings
        self.cache = {}
        self.usage = {}
        self.lock = asyncio.Lock()

    @property
    def base(self):
        return self.settings.litellm_api_base.rstrip('/').removesuffix('/v1')

    @property
    def headers(self):
        return {'Authorization': 'Bearer ' + self.settings.litellm_api_key}

    async def limits(self, model):
        configured = self.settings.model_context_limits.get(model)
        model = gateway_model(model)
        if configured is None:
            configured = self.settings.model_context_limits.get(model)
        if configured is not None:
            return ModelContextLimits.model_validate(configured)
        key = (self.base, hashlib.sha256(self.settings.litellm_api_key.encode()).digest(), model)
        async with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(self.base + '/model/info', headers=self.headers,
                                                params={'include_team_models': 'true'})
                    response.raise_for_status()
                    rows = [row for row in response.json()['data'] if row.get('model_name') == model]
                candidates = []
                for row in rows:
                    info = row.get('model_info', {})
                    # max_tokens is ambiguous (often an output limit). Never use
                    # it as a context window. Absent an explicit shared window,
                    # reserving output inside max_input_tokens is conservative.
                    input_limit = positive(info.get('max_input_tokens'))
                    output_limit = positive(info.get('max_output_tokens'))
                    window = positive(info.get('context_window')) or input_limit
                    candidates.append(ModelContextLimits(context_window=window,
                        max_input_tokens=input_limit, max_output_tokens=output_limit))
                if not candidates:
                    raise ValueError('No limits for selected alias')
                # A routed alias must fit every candidate deployment.
                limits = ModelContextLimits(**{field: min(getattr(c, field) for c in candidates)
                    for field in ('context_window', 'max_input_tokens', 'max_output_tokens')})
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                headers = {'X-Taskonaut-Failure-Stage': 'model_metadata',
                           'X-Taskonaut-Error-Stage': 'context_preparation',
                           'X-Taskonaut-Upstream-Error-Type': safe_error({'cause_type': type(exc).__name__}).get('cause_type', 'Exception')}
                detail = ('The selected model has no verified context limits. '
                          'Configure MODEL_CONTEXT_LIMITS or allow gateway model metadata access.')
                if isinstance(exc, httpx.HTTPStatusError):
                    upstream = exc.response
                    headers['X-Taskonaut-Upstream-Status'] = str(upstream.status_code)
                    headers.update({name: value for name, value in request_ids(upstream.headers).items()
                                    if '/' not in value and public_text(value) == value})
                    try:
                        headers['X-Taskonaut-Error-Code'] = provider_error(json.loads(upstream.content[:8192]))
                    except (ValueError, RecursionError):
                        headers['X-Taskonaut-Error-Code'] = 'unknown'
                    if upstream.status_code in {401, 403}:
                        detail = ('The gateway rejected model metadata access '
                                  f'(HTTP {upstream.status_code}). An administrator must verify the configured '
                                  'gateway credentials and metadata access before model preparation can continue.')
                # Keep the 503 API contract; preserve the distinct observed
                # upstream status without forwarding its body, URL or headers.
                raise HTTPException(503, detail, headers=headers) from None
            if len(self.cache) >= 128:
                self.cache.clear()
            self.cache[key] = (time.monotonic() + 300, limits)
            return limits

    @staticmethod
    def fingerprint(payload):
        # Cache directives move between turns without changing model input.
        # Keep only hashes and sizes, never a second copy of private context.
        def clean(value, wire=True):
            if isinstance(value, list):
                return [clean(item, wire) for item in value]
            if isinstance(value, dict):
                return {key: clean(item, wire and key in {'content', 'system', 'tools'})
                        for key, item in value.items() if not (wire and key == 'cache_control')}
            return value
        def part(value):
            raw = json.dumps(clean(value), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
            return hashlib.sha256(raw).digest(), len(raw)
        field = 'messages' if 'messages' in payload else 'input'
        items = payload.get(field, [])
        static = {key: payload[key] for key in ('model', 'system', 'instructions', 'tools',
                  'tool_choice', 'response_format', 'text') if key in payload}
        return part(static), tuple(part(item) for item in (items if isinstance(items, list) else [items]))

    def usage_key(self, scope, model):
        return self.base, hashlib.sha256(self.settings.litellm_api_key.encode()).digest(), scope, model

    def remember(self, payload, usage, scope):
        tokens = positive(usage.get('prompt_tokens'))
        if not scope or tokens is None or payload.get('truncation') == 'auto':
            return
        if len(self.usage) >= 128:
            self.usage.clear()
        self.usage[self.usage_key(scope, payload['model'])] = (time.monotonic() + 300, self.fingerprint(payload), tokens)

    async def count(self, payload, *, input_budget=0, scope=''):
        messages, byte_count, images = counting_input(payload)
        tokens, method = byte_count, 'utf8_upper_estimate'
        anchor = self.usage.get(self.usage_key(scope, payload['model'])) if scope else None
        if anchor and anchor[0] > time.monotonic():
            static, parts = self.fingerprint(payload)
            old_static, old_parts = anchor[1]
            if static == old_static and parts[:len(old_parts)] == old_parts:
                delta = parts[len(old_parts):]
                # Newly added images still require the provider counter. An
                # unchanged image prefix is already included in response usage.
                field = 'messages' if 'messages' in payload else 'input'
                items = payload.get(field, [])
                if isinstance(items, list):
                    images = counting_input({field: items[len(old_parts):]})[2]
                tokens = anchor[2] + sum(size + 16 for _, size in delta)
                method = 'usage_plus_utf8_delta'
        # Ordinary turns have no counting round trip. Exact counting is a
        # fallback for uncertain/large inputs, not the native compaction loop.
        if not images and tokens < input_budget * .8:
            return tokens, method
        conservative = tokens
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(self.base + '/utils/token_counter', params={'call_endpoint': 'true'},
                    headers=self.headers, json={'model': gateway_model(payload['model']), 'messages': messages})
                response.raise_for_status()
                value = response.json()
                count = positive(value.get('total_tokens'))
                if count is None or value.get('error'):
                    raise ValueError('Invalid token count')
                kind = value.get('tokenizer_type', '')
                provider_counter = kind in {'openai_api', 'anthropic_api', 'google_api', 'gemini_api'}
                if images and not provider_counter:
                    raise ValueError('No verified provider image counter')
                # A generic tokenizer may be for a different model family (for
                # example an OpenAI fallback for GLM). Do not trust a smaller
                # count than the text byte bound in that case.
                tokens = count if provider_counter else max(count, conservative)
                method = 'provider_serialization_estimate' if provider_counter else 'conservative_gateway_estimate'
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            if images:
                raise HTTPException(503, 'Image token counting is unavailable. The request was not sent to the model.') from None
        return tokens, method

    async def allocation(self, payload):
        """Resolve available input room without counting an incomplete request."""
        limits = await self.limits(payload['model'])
        supplied = [payload[key] for key in ('max_tokens', 'max_completion_tokens', 'max_output_tokens') if key in payload]
        if any(positive(value) is None for value in supplied):
            raise HTTPException(422, 'Invalid output limit.')
        if len(supplied) > 1:
            raise HTTPException(422, 'Specify only one output-token limit.')
        # Without a configured default, reserve the model maximum. Do not
        # silently reduce or insert any generation field in the actual request.
        output = supplied[0] if supplied else (limits.default_output_tokens or limits.max_output_tokens)
        if output > limits.max_output_tokens:
            raise HTTPException(422, 'The requested output allowance exceeds the selected model maximum.')
        capacity = min(limits.max_input_tokens, limits.context_window - output)
        # Reserve protocol/translation overhead and estimation uncertainty.
        available = capacity - max(512, math.ceil(capacity * .1))
        if available <= 0:
            raise HTTPException(422, 'The selected model has no input room with this output allowance. '
                'Choose compatible model limits or an explicit output allowance.')
        return InputAllocation(available, output, limits.context_window)

    async def measure(self, payload, *, scope=''):
        allocation = await self.allocation(payload)
        tokens, method = await self.count(payload, input_budget=allocation.input_budget, scope=scope)
        return Budget(tokens, allocation.input_budget, allocation.output_tokens, allocation.context_window, method)

    async def check(self, payload, *, scope=''):
        budget = await self.measure(payload, scope=scope)
        if budget.input_tokens > budget.input_budget:
            raise ContextPressure(budget.public())
        return budget


class SourceContextBudgetExceeded(ValueError):
    def __init__(self, reason: Literal['limit_requests', 'limit_pages', 'limit_items', 'limit_bytes', 'limit_time']):
        self.reason = reason
        super().__init__(reason)


class SourceContextBudget:
    """Account for context acquisition without performing I/O."""

    def __init__(self, limits: 'ContextLimits', *, clock: Callable[[], float] = time.monotonic):
        self.limits = limits
        self._clock = clock
        self._start = clock()
        self._deadline = self._start + limits.seconds
        self._requests = self._pages = self._items = self._bytes = self._wire_bytes = 0

    def remaining_timeout(self) -> float:
        now = self._clock()
        if now < self._start or now >= self._deadline:
            raise SourceContextBudgetExceeded('limit_time')
        return self._deadline - now

    def before_request(self) -> float:
        remaining = self.remaining_timeout()
        if self._wire_bytes >= self.limits.bytes:
            raise SourceContextBudgetExceeded('limit_bytes')
        if self._requests >= self.limits.requests:
            raise SourceContextBudgetExceeded('limit_requests')
        self._requests += 1
        return remaining

    def admit_chunk(self, chunk: bytes) -> None:
        admit_source_chunk((self,), chunk)

    def _admit_chunk_buffer(self, chunk: bytes) -> None:
        self.remaining_timeout()
        if self._wire_bytes > self.limits.bytes or len(chunk) > self.limits.bytes - self._bytes:
            raise SourceContextBudgetExceeded('limit_bytes')
        self._bytes += len(chunk)

    def admit_page(self) -> None:
        self.remaining_timeout()
        if self._pages >= self.limits.pages:
            raise SourceContextBudgetExceeded('limit_pages')
        self._pages += 1

    def admit_items(self, count: int) -> None:
        self.remaining_timeout()
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError('Item count must be a nonnegative integer.')
        if count > self.limits.items - self._items:
            raise SourceContextBudgetExceeded('limit_items')
        self._items += count

    def usage(self) -> dict[str, int | float]:
        return {'requests': self._requests, 'pages': self._pages, 'items': self._items,
                'wire_bytes': self._wire_bytes, 'seconds': max(0.0, self._clock() - self._start)}


def _admit_source(budgets, attribute, method, *args):
    if not budgets or any(not isinstance(budget, SourceContextBudget) for budget in budgets):
        raise ValueError('At least one source budget is required.')
    if len({id(budget) for budget in budgets}) != len(budgets):
        raise ValueError('Source budgets must be distinct.')
    prior = [(budget, getattr(budget, attribute)) for budget in budgets]
    try:
        return [getattr(budget, method)(*args) for budget in budgets]
    except BaseException:
        # Synchronous admission must not retain earlier reservations when a
        # later budget expires or rejects the same request/page/item/chunk.
        for budget, value in prior:
            setattr(budget, attribute, value)
        raise


def admit_source_request(budgets: tuple[SourceContextBudget, ...]) -> float:
    return min(_admit_source(budgets, '_requests', 'before_request'))


def admit_source_chunk(budgets: tuple[SourceContextBudget, ...], chunk: bytes) -> None:
    if not budgets or any(not isinstance(budget, SourceContextBudget) for budget in budgets):
        raise ValueError('At least one source budget is required.')
    if len({id(budget) for budget in budgets}) != len(budgets):
        raise ValueError('Source budgets must be distinct.')
    if not isinstance(chunk, bytes):
        raise TypeError('Wire chunks must be bytes.')
    # The transport has already delivered this chunk, even if no buffer may retain it.
    for budget in budgets:
        budget._wire_bytes += len(chunk)
    _admit_source(budgets, '_bytes', '_admit_chunk_buffer', chunk)


def admit_source_page(budgets: tuple[SourceContextBudget, ...]) -> None:
    _admit_source(budgets, '_pages', 'admit_page')


def admit_source_items(budgets: tuple[SourceContextBudget, ...], count: int) -> None:
    _admit_source(budgets, '_items', 'admit_items', count)
