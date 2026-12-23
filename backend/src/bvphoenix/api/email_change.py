"""Moving an account to another mailbox. Rules: ``services.email_change``."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import require_user
from bvphoenix.auth.password_login import confirm_identity
from bvphoenix.config import Settings, get_settings
from bvphoenix.db.models import User
from bvphoenix.db.session import get_db
from bvphoenix.middleware.audit_dependency import AuditDep
from bvphoenix.middleware.problem_details import problem
from bvphoenix.services.email_change import (
    LinkNotValid,
    confirm_email_change,
    request_email_change,
    undo_email_change,
)
from bvphoenix.services.email_delivery import run_in_background as run_email_delivery
from bvphoenix.services.rate_limit import LOGIN_LIMIT, limiter

router = APIRouter()


class EmailChangeIn(BaseModel):
    new_email: EmailStr
    current_password: str
    # Needed when the account has a second factor.
    totp_code: str | None = None


class EmailChangeTokenIn(BaseModel):
    token: str = Field(min_length=16, max_length=512)


class EmailChangedOut(BaseModel):
    email: EmailStr


def _link_problem():
    return problem(
        status.HTTP_400_BAD_REQUEST,
        "email_change_link_invalid",
        "this link has expired or was already used",
    )


@router.post("/me/email-change", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit(LOGIN_LIMIT)
async def start_email_change(
    request: Request,
    body: EmailChangeIn,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    audit: AuditDep,
) -> dict[str, str]:
    """Mail the new address a link that moves the account to it.

    Same answer when the address already has an account: only that mailbox
    is told."""
    await confirm_identity(
        user,
        request=request,
        password=body.current_password,
        totp_code=body.totp_code,
        audit=audit,
    )
    pending = await request_email_change(
        db, user=user, new_email=body.new_email, requested_by=user, settings=settings
    )
    await db.commit()
    if pending is not None:
        background_tasks.add_task(run_email_delivery, pending.delivery_id, pending.message)
    await audit.log(
        action="email_change_requested",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
    )
    return {"status": "accepted"}


@router.post("/auth/email-change/confirm", response_model=EmailChangedOut)
@limiter.limit(LOGIN_LIMIT)
async def confirm(
    request: Request,
    body: EmailChangeTokenIn,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    audit: AuditDep,
) -> EmailChangedOut:
    """The link sent to the new address. Opens no session: the person signs
    in with the new address. The page calls it on a click, so a scanner that
    opens links does not spend it."""
    try:
        user, notice, attached = await confirm_email_change(db, raw=body.token, settings=settings)
        out = EmailChangedOut(email=user.email)
        await db.commit()
    except (LinkNotValid, IntegrityError):
        # IntegrityError: somebody registered the address meanwhile.
        await db.rollback()
        raise _link_problem() from None
    background_tasks.add_task(run_email_delivery, notice.delivery_id, notice.message)
    await audit.log(
        action="email_changed",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
    )
    for item in attached:
        await audit.log(
            action="invitation_attached",
            actor_subject_id=user.subject_id,
            resource_kind=item.resource_kind,
            resource_id=item.resource_id,
            metadata=item.as_audit_metadata(),
        )
    return out


@router.post("/auth/email-change/undo", response_model=EmailChangedOut)
@limiter.limit(LOGIN_LIMIT)
async def undo(
    request: Request,
    body: EmailChangeTokenIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    audit: AuditDep,
) -> EmailChangedOut:
    """The link in the notice to the old address: puts it back, ends every
    session and discards the password. A new one comes from the reset."""
    try:
        user = await undo_email_change(db, raw=body.token)
        out = EmailChangedOut(email=user.email)
        await db.commit()
    except (LinkNotValid, IntegrityError):
        await db.rollback()
        raise _link_problem() from None
    await audit.log(
        action="email_change_undone",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
    )
    return out
