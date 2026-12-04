"""Read one installed bot and resolve the signed Slack installation selector."""

from __future__ import annotations

import json
from typing import Any, TypeGuard, cast

from app.connection_authority import authority
from app.connector_errors import ConnectorError
from app.slack_format import ID
from app.slack_origin import installation_authority
from fastapi import HTTPException


class SlackInstallationUnavailable(HTTPException):
    """The requested bot connection is absent or disabled."""

    def __init__(self):
        super().__init__(503, "The Slack installation is unavailable.")


def installation(store, connectors, security, instance_id: str, *, connection=None, require_enabled=True) -> dict:
    """Combine the exact bot and credential epoch from one source snapshot."""
    rows = store.rows("SELECT * FROM connections WHERE instance_id=?", (instance_id,), connection=connection)
    if len(rows) != 1 or rows[0]["provider"] != "slack" or not rows[0]["encrypted"]:
        raise SlackInstallationUnavailable()
    try:
        bot = connectors.slack_installation(instance_id, connection=connection)
        policy = connectors.policy(instance_id, connection=connection)
        if require_enabled and not policy["enabled"]:
            raise SlackInstallationUnavailable()
    except ConnectorError as error:
        if error.code == "connection_not_found":
            raise SlackInstallationUnavailable() from None
        raise
    if not bot.get("installed") or store.rows(
        "SELECT * FROM connections WHERE instance_id=?", (instance_id,), connection=connection,
    ) != rows:
        raise SlackInstallationUnavailable()
    credentials = json.loads(security.decrypt(rows[0]["encrypted"]))
    saved_bot = credentials.get("bot") or {}
    epoch = authority(credentials, rows[0]["encrypted"])
    return {
        "installed": True,
        "team_id": bot.get("team_id"),
        "user_id": bot.get("user_id"),
        "app_id": bot.get("app_id"),
        "bot_id": bot.get("bot_id"),
        "scopes": bot.get("scopes", []),
        "instance_id": instance_id,
        "generation": rows[0]["generation"],
        "epoch": epoch,
        "enabled": bool(policy["enabled"]),
        "read_only": bool(policy["read_only"]),
        "authority": installation_authority(epoch, bot.get("team_id"), bot.get("user_id")),
        "ingress": saved_bot.get("slack_ingress") is True,
        "enterprise_install": saved_bot.get("is_enterprise_install") is True,
    }


async def snapshot(db, schema: str | None, security, settings, instance_id: str) -> dict:
    from app.connectors import Connectors

    from .product_connection_store import ConnectionSnapshot

    def read(session):
        store = ConnectionSnapshot(session, schema)
        connectors = Connectors(cast(Any, store), security, settings)
        return installation(store, connectors, security, instance_id)

    return await db.run_sync(read)


def _identifier(value: object, prefix: str) -> TypeGuard[str]:
    return isinstance(value, str) and value.startswith(prefix) and ID.fullmatch(value) is not None


def selector_rows(store, *, connection=None) -> list[str]:
    """Every stored Slack instance that may hold a signed installation."""
    return [
        row["instance_id"]
        for row in store.rows(
            "SELECT instance_id FROM connections WHERE provider=? AND encrypted IS NOT NULL",
            ("slack",), connection=connection,
        )
    ]


def selector_identities(store, security, instance_ids, *, connection=None) -> list[dict | None]:
    """One identity per stored instance; ``None`` keeps a vanished row blocking."""
    return [
        selector_identity(store, security, instance_id, connection=connection)
        for instance_id in instance_ids
    ]


def verified_selector(identity: dict) -> tuple[str, str, str] | None:
    """The exact signed selector this installation can prove, or ``None``.

    A signed event names one workspace app, team and bot user; an enterprise,
    bot-less or incomplete identity can never be verified by the intake.
    """
    if identity["without_bot"] or identity["enterprise_install"]:
        return None
    app, team, user = identity["app_id"], identity["team_id"], identity["user_id"]
    if not (_identifier(app, "A") and _identifier(team, "T") and _identifier(user, "U")):
        return None
    return app, team, user


def resolved_instance(identities: list[dict | None], selector: tuple[str, str, str | None]) -> str:
    """The one installation a signed selector addresses; refuse ambiguity."""
    matching, unknown = [], False
    for identity in identities:
        relation = selector_relation(identity, selector) if identity else "unknown"
        if relation == "unrelated":
            continue
        if relation == "unknown" or identity is None:
            # A readable-but-incomplete or enterprise row is not proof of a
            # different installation, so it must block a sibling win.
            unknown = True
            continue
        matching.append(identity["instance_id"])
    if unknown or len(matching) != 1:
        raise HTTPException(403, "Slack installation could not be uniquely verified.")
    return matching[0]


def verified_identity(installed: dict, selector: tuple[str, str, str | None]) -> bool:
    """The matched installation is the enabled signed bot this event addresses."""
    app, team, user = selector
    return bool(
        installed["ingress"] and installed["enabled"] and installed["app_id"] == app
        and installed["team_id"] == team and installed.get("user_id")
        and (user is None or installed["user_id"] == user)
    )


def ingress_installation(store, connectors, security) -> dict | None:
    """The installed ingress bot the signed intake would actually verify, if any.

    One snapshot feeds the intake's own selection and identity rules. Read
    failures propagate: an unreadable installation is not an absent channel.
    """
    with store.connect() as connection:
        identities = selector_identities(
            store, security, selector_rows(store, connection=connection), connection=connection,
        )
        selectors = list(dict.fromkeys(
            selector for identity in identities
            if identity is not None and (selector := verified_selector(identity)) is not None
        ))
        for selector in selectors:
            try:
                instance_id = resolved_instance(identities, selector)
            except HTTPException:
                continue
            try:
                installed = installation(
                    store, connectors, security, instance_id,
                    connection=connection, require_enabled=False,
                )
            except SlackInstallationUnavailable:
                continue
            if verified_identity(installed, selector):
                return installed
    return None


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def signed_selector(payload: dict, *, interaction: bool) -> tuple[str, str, str | None]:
    """Only use installation context Slack included in the signed envelope."""
    app = payload.get("api_app_id")
    if interaction:
        value = payload.get("team")
        team = value.get("id") if isinstance(value, dict) else None
        if payload.get("is_enterprise_install") is True:
            raise HTTPException(403, "Slack enterprise installations are not supported.")
        # A block action need not carry authorizations. A human user or the
        # clicked message's author is not evidence of the bot installation.
        bot_user = None
    else:
        team = payload.get("team_id")
        if payload.get("context_team_id", team) != team:
            raise HTTPException(403, "Slack event workspace context does not match.")
        authorized = payload.get("authorizations")
        bot_users = {
            entry.get("user_id")
            for entry in authorized
            if isinstance(entry, dict) and entry.get("team_id") == team and entry.get("is_bot") is True
            and entry.get("is_enterprise_install") is not True and _identifier(entry.get("user_id"), "U")
        } if isinstance(authorized, list) else set()
        if len(bot_users) != 1:
            raise HTTPException(403, "Slack did not identify one authorized workspace bot.")
        bot_user = next(iter(bot_users))
    if not _identifier(app, "A") or not _identifier(team, "T"):
        raise HTTPException(403, "Slack did not identify the workspace installation.")
    return app, team, bot_user


def selector_identity(store, security, instance_id: str, *, connection=None) -> dict | None:
    """Non-secret signed-selector fields, readable without the grant policy."""
    rows = store.rows("SELECT provider,encrypted FROM connections WHERE instance_id=?", (instance_id,), connection=connection)
    if len(rows) != 1 or rows[0]["provider"] != "slack" or not rows[0]["encrypted"]:
        return None
    credentials = json.loads(security.decrypt(rows[0]["encrypted"]))
    bot = _mapping(credentials.get("bot"))
    team = _mapping(bot.get("team"))

    def text(value):
        return value if isinstance(value, str) and value else None

    # A verified OAuth user grant that names no workspace bot can never be the
    # installation a signed bot event addresses. A row that names a bot stays a
    # candidate even when its token is missing, so a sibling cannot win.
    botless = bool(
        text(credentials.get("access_token"))
        and credentials.get("kind") == "oauth"
        and not any(text(bot.get(key)) for key in ("access_token", "app_id", "bot_user_id", "bot_id"))
        and not text(team.get("id"))
        and _identifier(credentials.get("team_id"), "T")
    )

    return {
        "instance_id": instance_id,
        "app_id": text(bot.get("app_id")),
        "team_id": text(team.get("id")),
        "user_id": text(bot.get("bot_user_id")),
        "enterprise_install": bot.get("is_enterprise_install") is True,
        "without_bot": botless,
    }


def selector_relation(identity: dict, selector: tuple[str, str, str | None]) -> str:
    """`unrelated` only when signed context proves it; anything else is a match or unknown.

    A disabled or malformed-policy installation must still count as a possible
    match, otherwise a sibling could win an incoming signed event.
    """
    app, team, user = selector
    if identity["without_bot"]:
        # No workspace bot means no signed bot event can address this account;
        # only an unreadable bot identity stays `unknown` below.
        return "unrelated"
    if identity["team_id"] is not None and identity["team_id"] != team:
        return "unrelated"
    if identity["app_id"] is not None and identity["app_id"] != app:
        return "unrelated"
    if user is not None and identity["user_id"] is not None and identity["user_id"] != user:
        return "unrelated"
    if identity["enterprise_install"]:
        return "unknown"
    if identity["team_id"] is None or identity["app_id"] is None or (
        user is not None and identity["user_id"] is None
    ):
        return "unknown"
    return "match"
