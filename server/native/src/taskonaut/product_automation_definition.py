"""Persisted native schedule selection; authoring names exact connection grants."""

from app.automation_definitions import Definition as SourceDefinition

from .agent_graph_contracts import GraphReference
from .model_catalog import ModelSelection


class Definition(SourceDefinition):
    graph: GraphReference | None = None
    selection: ModelSelection | None = None
