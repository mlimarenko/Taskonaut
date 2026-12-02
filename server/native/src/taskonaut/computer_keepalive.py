"""Keep an admitted turn's existing Modal computer alive until its save settles.

Temporal owns the timer. Each tick is a short, independently authorized activity;
it never allocates a computer, restores a snapshot, or repeats an agent action.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from fastapi import HTTPException
from temporalio import activity

from .contracts import RunScope
from .workspace_recovery import locked_scope

VERSION = "taskonaut-active-computer-keepalive-v1"


@dataclass
class Keepalive:
    active: bool
    delay: int = 20


@activity.defn(name="taskonaut_keep_computer_alive_v1")
async def keep_computer_alive(scope: RunScope) -> Keepalive:
    from .runtime import current

    runtime = current()
    database = runtime.database
    delay = min(60, max(1, runtime.settings.computer_idle_timeout // 3))
    try:
        async with database.sessions.begin() as db:
            # Answer acceptance can change running -> saving while this tick
            # waits for a lock. Both are active phases of the same admitted turn.
            session, turn = await locked_scope(database, db, scope, status=("running", "saving"))
            await database.swarms.authorize(db, turn, scope=scope)
            reference = json.loads(session.workspace or "null")
            if reference is None:
                # On-demand acquisition may happen later in this same turn.
                return Keepalive(True, delay)
            # Historical computer records must never cause provider I/O.
            return Keepalive(False)
    except (PermissionError, HTTPException):
        return Keepalive(False)
