"""Durable root graph scheduling and terminal results."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .agent_graph_contracts import GraphBinding, NodeResult


class GraphFrontier(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ready_visits: tuple[int, ...]
    # ``serial`` is the verified admission's own cursor path, never a scheduler
    # wave; it always carries no ready visits.
    status: Literal["active", "completed", "blocked", "serial"]
    reason: str | None = None

    @model_validator(mode="after")
    def validate_serial(self) -> "GraphFrontier":
        if self.status == "serial" and self.ready_visits:
            raise ValueError("A serial frontier has no ready visits.")
        return self


class GraphTerminalReceipt(BaseModel):
    """One settled terminal root visit read back from durable state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ordinal: int = Field(strict=True, ge=1)
    label: str = Field(min_length=1, max_length=200)
    binding: GraphBinding
    output: NodeResult
    conversation: str
    feedback: str | None = Field(default=None, max_length=4100)

    @property
    def summary(self) -> str:
        if self.feedback is not None:
            return f"{self.output.summary}\n\n{self.feedback}"
        return self.output.summary
