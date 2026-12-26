"""SonarQube remediation finding confirmation rules."""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.connector_errors import ConnectorError
from pydantic_ai.exceptions import ToolFailed

if TYPE_CHECKING:
    from ..connector_effects import ConnectorEffect
    from ..contracts import Grant, RunScope
    from .remediation_admission import SonarRead


class SonarQubeRules:
    connections: Any

    if TYPE_CHECKING:
        def _context_read(self, scope: RunScope, grant: Grant, operation: str,
                          arguments: dict[str, Any]) -> dict[str, Any]: ...
        async def call[T](self, operation: Callable[[Any], Awaitable[T]], *,
                          authorize: Callable[[], Awaitable[None]] | None = None,
                          recheck: bool = False, effect: ConnectorEffect | None = None) -> T: ...

    @staticmethod
    def _remediation_sonar_grant(scope: RunScope, read: SonarRead) -> Grant:
        selected = next((grant for grant in scope.grants if grant.id == read.grant_id), None)
        if selected is None or selected.kind != "sonarqube" or not selected.read_only:
            raise PermissionError("SonarQube remediation requires its separate read-only grant.")
        return selected

    async def _recheck_remediation_sonar(
        self, scope: RunScope, read: SonarRead, authorize: Callable[[], Awaitable[None]],
    ) -> str:
        from app.integrations.remediation import SONAR_READ_OPERATION

        grant = self._remediation_sonar_grant(scope, read)
        args = self._context_read(scope, grant, SONAR_READ_OPERATION, read.arguments.model_dump(mode="json"))
        service = self.connections
        if scope.goal_contract is not None:
            await service.database.authorize_goal_tool(
                scope, SONAR_READ_OPERATION, args, grant_id=grant.id, claim=False,
            )
        credentials = await service.credentials(scope, grant)

        async def observe(bound: Any) -> Any:
            config = bound.sonarqube.configuration(credentials)
            return await bound.sonarqube.project_findings(args, config)

        try:
            result = await self.call(observe, authorize=authorize, recheck=True)
            read.confirm(result)
        except (ConnectorError, ValueError) as error:
            raise ToolFailed(str(error)) from None
        # The canonical adapter builds the link from the authorized endpoint and
        # the pinned issue key; provider messages never become MR text.
        return result["findings"][0]["link"]
