import math
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ArgumentIssue(BaseModel):
    """Public location only. The rejected value and provider errors stay private."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    field: str = Field(pattern=r"^[a-zA-Z_]\w*(?:\[\d+\]|\.[a-zA-Z_]\w*)*$", max_length=160)
    path: str | None = Field(default=None, max_length=256)
    line: int | None = Field(default=None, ge=1, le=2**31 - 1)
    expected_length: int | None = Field(default=None, ge=1, le=1048576)
    actual_length: int | None = Field(default=None, ge=0, le=1048576)
    format: Literal["lowercase hex"] | None = None

    @field_validator("path")
    @classmethod
    def relative_path(cls, value):
        if value is not None and (
            not re.fullmatch(r"[\w./+-]+", value) or any(p in {"", ".", ".."} for p in value.split("/"))
        ):
            raise ValueError("Invalid diagnostic path.")
        return value

    def location(self) -> str:
        text = self.field
        if self.path:
            text += f" ({self.path}" + (f":{self.line}" if self.line else "") + ")"
        if self.expected_length:
            text += f": expected {self.expected_length} characters"
            if self.format:
                text += f" ({self.format})"
            if self.actual_length is not None:
                text += f", got {self.actual_length}"
        return text


def retry_after_seconds(value: str | None) -> int | None:
    """Keep a provider minimum beyond the longest policy window out of reach."""
    if not value:
        return None
    text = value.strip()
    if text.isascii() and text.isdecimal():
        digits = text.lstrip("0") or "0"
        return min(int(digits), 86401) if len(digits) <= 5 else 86401
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is not None:
            return min(86401, max(0, math.ceil((when - datetime.now(UTC)).total_seconds())))
    except (TypeError, ValueError, OverflowError):
        pass
    return None


class ConnectorError(Exception):
    """Safe provider failure metadata; never include credentials or raw payloads."""
    def __init__(self, message, *, code='provider_error', dispatched=None,
                 retryable=False, status_code=None, retry_after=None, rejected=False, transient_category=None):
        super().__init__(message)
        self.code, self.dispatched = code, dispatched
        self.retryable, self.status_code, self.retry_after = retryable, status_code, retry_after
        self.rejected = rejected
        self.transient_category = transient_category

    def receipt(self, *, write=False):
        uncertain = bool(write and self.dispatched is not False and not self.rejected)
        return {'error': str(self), 'code': self.code, 'dispatched': self.dispatched,
                'outcome': 'unknown' if uncertain else 'rejected' if self.rejected or self.dispatched is False else 'failed',
                'outcome_uncertain': uncertain, 'retryable': bool(self.retryable and not uncertain),
                'status_code': self.status_code, 'retry_after_seconds': self.retry_after,
                'instruction': 'Verify the destination before retrying a write.' if uncertain else
                               'Correct the reported condition before retrying; no uncertain write needs replay.'}
