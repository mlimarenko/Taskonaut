"""Shared frozen models and limits for finite context requests."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)


class ContextLimits(FrozenModel):
    requests: int = Field(gt=0, le=10000, strict=True)
    pages: int = Field(gt=0, le=1000, strict=True)
    items: int = Field(gt=0, le=100000, strict=True)
    bytes: int = Field(gt=0, le=20000000, strict=True)
    seconds: float = Field(gt=0, le=3600, allow_inf_nan=False)


class FacetPolicy(FrozenModel):
    name: str = Field(min_length=1, max_length=128)
    required: bool = Field(strict=True)
    max_age_seconds: float = Field(gt=0, allow_inf_nan=False)
    refresh: Literal["input", "resume", "package"]
    limits: ContextLimits
