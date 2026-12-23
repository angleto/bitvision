"""Cron: delete the changes of address nobody can confirm or undo any more.

Each row holds two addresses and, while it can be undone, a password hash
(``services.email_change.purge_finished``).
"""

from __future__ import annotations

from typing import Any

from bvphoenix.db.engine import make_async_engine
from sqlalchemy.ext.asyncio import AsyncSession

from bvworkers.config import get_settings


async def purge_email_changes(ctx: dict) -> dict[str, Any]:  # type: ignore[type-arg]
    from bvphoenix.db.session import SERVICE_SUBJECT, set_current_subject
    from bvphoenix.services.email_change import purge_finished

    engine = make_async_engine(get_settings().database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            await set_current_subject(db, SERVICE_SUBJECT)
            deleted = await purge_finished(db)
            await db.commit()
        return {"status": "ok", "deleted": deleted}
    finally:
        await engine.dispose()
