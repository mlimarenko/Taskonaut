"""Native local-account credential changes shared by Settings and maintenance."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Turn, User
from .product_mcp_models import PersonalMcpToken
from .security import password_hash

if TYPE_CHECKING:
    from .database import Database


async def change_local_account(
    database: Database, db: AsyncSession, row: User, changes: dict[str, Any],
) -> User:
    """Apply one account change and fence every session and active turn.

    Settings and the supported maintenance command use this owner so a
    credential change can never keep an old session token or running turn
    authorized. The database owns the canonical turn-stop transition.
    """
    if "password" in changes:
        secret = changes["password"]
        if not isinstance(secret, SecretStr):
            raise TypeError("A local password change requires a SecretStr value.")
        changes = {**changes, "password": await asyncio.to_thread(password_hash, secret.get_secret_value())}
    for key, value in changes.items():
        setattr(row, key, value)
    row.auth_version += 1
    # Tokens bound to the previous version can no longer be used or listed as current.
    await db.execute(delete(PersonalMcpToken).where(PersonalMcpToken.user_id == row.id))
    await database.stop_turns(db, Turn.actor_id == row.id)
    return row
