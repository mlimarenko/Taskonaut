"""User-level composer defaults stored alongside other user preferences."""

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .goal_contracts import FolderDelivery

QUICK_ACTION_LABEL_MAX = 80
QUICK_ACTION_PROMPT_MAX = 1000
QUICK_ACTION_TEMPLATES_MAX = 100
QUICK_ACTION_TEMPLATES_BYTES = 100_000
SESSION_LIST_ORDER_ITEM_MAX = 200
SESSION_LIST_ORDER_MAX = 1000
SESSION_LIST_BYTES = 100_000


class QuickActionTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_serialization_defaults_required=True)

    label: str = Field(min_length=1, max_length=QUICK_ACTION_LABEL_MAX)
    prompt: str = Field(min_length=1, max_length=QUICK_ACTION_PROMPT_MAX)

    @field_validator("label", "prompt")
    @classmethod
    def trimmed(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("Quick action templates must be trimmed.")
        return value


class SessionListPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_serialization_defaults_required=True)

    mode: Literal["folders", "date", "unread", "none"] = "folders"
    sort: Literal["manual", "recent", "title"] = "recent"
    time: bool = True
    folder: bool = False
    counts: bool = True
    unread_only: bool = False
    order: list[Annotated[str, Field(min_length=1, max_length=SESSION_LIST_ORDER_ITEM_MAX)]] = Field(
        default_factory=list, max_length=SESSION_LIST_ORDER_MAX,
    )

    @field_validator("order")
    @classmethod
    def unique_order(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Session order must contain each session at most once.")
        return value


class GeneralPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    locale: Literal["ru", "en"] | None = None
    delivery_mode: Literal["when_idle", "asap"] = "when_idle"
    connection_ids: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, max_length=30,
    )
    # Presentation only: these graphs leave the account's composer chooser while
    # publication, pins, admissions and other accounts keep every graph.
    hidden_graph_ids: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=100,
    )
    quick_action_templates: list[QuickActionTemplate] = Field(
        default_factory=list, max_length=QUICK_ACTION_TEMPLATES_MAX,
    )
    folder_deliveries: list[FolderDelivery] = Field(default_factory=list, max_length=100)
    session_list: SessionListPreferences = Field(default_factory=SessionListPreferences)

    @field_validator("quick_action_templates")
    @classmethod
    def bounded_quick_action_templates(cls, value: list[QuickActionTemplate]) -> list[QuickActionTemplate]:
        encoded = json.dumps([item.model_dump() for item in value], ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode()) > QUICK_ACTION_TEMPLATES_BYTES:
            raise ValueError("Quick action templates exceed the stored preference limit.")
        return value

    @field_validator("session_list")
    @classmethod
    def bounded_session_list(cls, value: SessionListPreferences) -> SessionListPreferences:
        encoded = json.dumps(value.model_dump(), ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode()) > SESSION_LIST_BYTES:
            raise ValueError("Session list preferences exceed the stored preference limit.")
        return value

    @field_validator("folder_deliveries")
    @classmethod
    def unique_folder_deliveries(cls, value: list[FolderDelivery]) -> list[FolderDelivery]:
        if len({item.folder_id for item in value}) != len(value):
            raise ValueError("Folder delivery must target each folder at most once.")
        return value


def preference_document(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def general_preferences(raw: str) -> dict:
    stored = preference_document(raw).get("general", {})
    if not isinstance(stored, dict):
        stored = {}
    # Ignore unknown stored keys so newer servers can add preferences safely.
    stored = {key: value for key, value in stored.items() if key in GeneralPreferences.model_fields}
    # An invalid historical locale must not discard valid composer preferences.
    if stored.get("locale") not in (None, "ru", "en"):
        stored.pop("locale", None)
    try:
        return GeneralPreferences.model_validate(stored).model_dump()
    except ValidationError:
        return GeneralPreferences().model_dump()
