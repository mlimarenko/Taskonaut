"""Optional installation selection for the independent acceptance reviewer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, model_validator

from .model_catalog import ModelSelection, validate_selection

if TYPE_CHECKING:
    from .settings import Settings

ACCEPTANCE_REVIEW_SELECTION_KIND = "acceptance_review_selection"


class AcceptanceReviewSelection(BaseModel):
    """Primary reviewer selection and an optional independent fallback."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_serialization_defaults_required=True,
    )

    primary: ModelSelection
    fallback: ModelSelection | None = None

    @model_validator(mode="after")
    def independent_fallback(self):
        if self.fallback is not None and self.fallback.model == self.primary.model:
            raise ValueError("The acceptance reviewer fallback model must differ from the primary model.")
        return self

    def model_selections(self) -> tuple[ModelSelection, ...]:
        if self.fallback is not None:
            return self.primary, self.fallback
        return (self.primary,)


def selection_event_identity(submission_id: str) -> str:
    return f"acceptance-review-selection:{submission_id}"


def selected_review(scope: object) -> AcceptanceReviewSelection | None:
    if getattr(scope, "acceptance_review_id", None) is None:
        return None
    value = getattr(scope, "acceptance_review", None)
    return value if isinstance(value, AcceptanceReviewSelection) else None


def _validate_fallback_effort(selection: AcceptanceReviewSelection, routes: list[object]) -> None:
    if selection.fallback is None:
        return
    primary_route, fallback_route = routes
    if (
        getattr(primary_route, "included_only", False) or getattr(fallback_route, "included_only", False)
    ) and selection.fallback.effort is None:
        raise ValueError("Fallback from or to an included-only route requires an explicit reasoning effort.")


def validate_acceptance_review_selection(
    settings: Settings, selection: AcceptanceReviewSelection,
) -> None:
    """Validate the declared routes and admitted efforts before serving."""
    routes: list[object] = []
    for item in selection.model_selections():
        try:
            route = settings.policy_route(item.model)
        except ValueError:
            raise ValueError("The acceptance reviewer selection requires a configured model route.") from None
        if route.protocol != "responses":
            raise ValueError("The acceptance reviewer selection supports only the Responses protocol.")
        validate_selection(route, item)
        routes.append(route)
    _validate_fallback_effort(selection, routes)


def authorize_acceptance_review_selection(
    settings: Settings, selection: AcceptanceReviewSelection, role: str,
) -> None:
    """Require provisioned routes and actor authorization for both selections."""
    routes: list[object] = []
    for item in selection.model_selections():
        try:
            route = settings.route_for(item.model)
        except ValueError:
            raise PermissionError("The acceptance reviewer model route is unavailable.") from None
        route.authorize(role)
        try:
            validate_selection(route, item)
        except ValueError as error:
            raise PermissionError(str(error)) from None
        routes.append(route)
    try:
        _validate_fallback_effort(selection, routes)
    except ValueError as error:
        raise PermissionError(str(error)) from None
