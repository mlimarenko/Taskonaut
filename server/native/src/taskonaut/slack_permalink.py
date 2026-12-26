"""Resolve a verified message's permalink without exposing bot credentials."""

import asyncio
from urllib.parse import urlsplit

from fastapi import HTTPException

from .message_sources import MessageSources
from .models import Message
from .product_slack_installation import SlackInstallationUnavailable
from .product_slack_models import ProductSlackBinding, SlackTurnSource


async def permalink(runtime, actor, session_id: str, message_id: int) -> str:
    slack = runtime.product_slack
    if slack is None:
        raise HTTPException(404, "Slack source unavailable.")
    async with runtime.database.sessions() as db:
        await runtime.database.allowed_session(db, session_id, actor)
        message = await db.get(Message, message_id)
        if message is None or message.session_id != session_id:
            raise HTTPException(404, "Message not found.")
        sources = await MessageSources.load(db, [message])
        _, source = sources.project(runtime.database, message)
        if not source or source.get("kind") != "slack":
            raise HTTPException(404, "Slack source unavailable.")
        binding = await db.get(ProductSlackBinding, session_id)
        authored = await db.get(SlackTurnSource, message.turn_id)
        if binding is None or authored is None or (
            (authored.instance_id, authored.team_id, authored.channel_id, authored.thread_ts)
            != (binding.instance_id, binding.team_id, binding.channel_id, binding.thread_ts)
        ) or (source.get("team_id"), source.get("channel_id"), source.get("message_ts")) != (
            authored.team_id, authored.channel_id, authored.message_ts,
        ):
            raise HTTPException(404, "Slack source unavailable.")
        try:
            installed = await slack.installation_in(db, binding.instance_id)
        except SlackInstallationUnavailable:
            raise HTTPException(404, "Slack source unavailable.") from None
        if not binding.matches_installation(installed):
            raise HTTPException(404, "Slack source unavailable.")
        channel, stamp = authored.channel_id, authored.message_ts
    try:
        async with asyncio.timeout(5):
            token = await slack.bot_token(installed)
            result = await slack.connectors.request("GET", "https://slack.com/api/chat.getPermalink",
                headers={"Authorization": "Bearer " + token}, params={"channel": channel, "message_ts": stamp})
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(503, "Slack source is unavailable.") from error
    await slack.require_installation(installed)
    await runtime.database.session(actor, session_id)
    value = result.get("permalink", "") if isinstance(result, dict) and result.get("ok") is True else ""
    if not isinstance(value, str):
        raise HTTPException(404, "Slack source unavailable.")
    try:
        parsed = urlsplit(value)
        if parsed.port not in (None, 443):
            raise ValueError()
    except ValueError:
        raise HTTPException(404, "Slack source unavailable.") from None
    if (parsed.scheme == "https" and (parsed.hostname or "").endswith(".slack.com")
            and parsed.username is None and parsed.password is None
            and parsed.path == f"/archives/{channel}/p{stamp.replace('.', '')}"):
        return parsed._replace(query="", fragment="").geturl()
    raise HTTPException(404, "Slack source unavailable.")
