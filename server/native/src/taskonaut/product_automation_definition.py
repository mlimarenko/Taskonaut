"""Persisted native schedule selection; authoring names exact connection grants."""

from app.automation_definitions import Definition as SourceDefinition
from pydantic import Field

from .agent_graph_contracts import GraphReference, LaunchParameters
from .model_catalog import ModelSelection


class Definition(SourceDefinition):
    graph: GraphReference | None = None
    selection: ModelSelection | None = None
    parameters: LaunchParameters | None = Field(default=None, exclude_if=lambda value: value is None)
