"""The devices a person is signed in on, and how long a login should last.

A session that outlives a day is only defensible if its owner can see it
and end it, so the two things ship together: the setting that lengthens
a login, and the list that makes one revocable. Neither is useful
without the other.

Scoping is by the authenticated caller throughout. An id that belongs to
somebody else and an id that does not exist give the same answer, so the
endpoint cannot be used to find out whether a session exists.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth import require_user
from bvphoenix.config import Settings, get_settings
from bvphoenix.db.models import User
from bvphoenix.db.models.user_sessions import SESSION_POLICIES
from bvphoenix.db.session import get_db
from bvphoenix.middleware.audit_dependency import AuditDep
from bvphoenix.middleware.problem_details import problem
from bvphoenix.services import sessions as sessions_svc
from bvphoenix.services.rate_limit import LOGIN_LIMIT, limiter

router = APIRouter()


class SessionOut(BaseModel):
    """One signed-in device.

    Carries no IP address and no token: the list exists so somebody can
    recognise their own devices well enough to revoke the right one, and
    ``current`` is what actually does that work.
    """

    id: str
    policy: str
    created_at: str
    last_seen_at: str
    expires_at: str | None = Field(
        default=None,
        description=(
            "When this login lapses from disuse. ``null`` for a persistent session, which does not."
        ),
    )
    hard_expires_at: str
    user_agent: str | None = None
    mfa_satisfied: bool
    # True for the session making this request, so the UI can label it
    # and not invite somebody to sign themselves out by accident.
    current: bool = False
    # Set when an administrator, rather than the account holder, chose
    # the policy. Somebody else lengthening access to your record is a
    # thing you get told.
    policy_set_by_admin: bool = False


class SessionListOut(BaseModel):
    sessions: list[SessionOut]
    policy: str
    effective_policy: str
    clamped_reason: str | None = None


class SessionPolicyIn(BaseModel):
    policy: str = Field(description=f"One of {', '.join(SESSION_POLICIES)}.")
    current_password: str | None = Field(
        default=None,
        description=("Required when the change makes sessions last longer. Shortening is free."),
    )


# Ordered by how much a stolen cookie is worth under each. Used to tell
# a loosening change from a tightening one.
_PERMISSIVENESS = {"standard": 0, "extended": 1, "persistent": 2}


def _out(row, *, current_id: uuid.UUID | None, by_admin: bool) -> SessionOut:
    return SessionOut(
        id=str(row.id),
        policy=row.policy,
        created_at=row.created_at.isoformat(),
        last_seen_at=row.last_seen_at.isoformat(),
        expires_at=row.idle_expires_at.isoformat() if row.idle_expires_at else None,
        hard_expires_at=row.hard_expires_at.isoformat(),
        user_agent=row.user_agent,
        mfa_satisfied=row.mfa_satisfied,
        current=current_id is not None and row.id == current_id,
        policy_set_by_admin=by_admin,
    )


@router.get("/me/sessions", response_model=SessionListOut)
async def list_my_sessions(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> SessionListOut:
    """Every device currently signed in as this account.

    ``effective_policy`` may differ from ``policy``: an unverified
    address is held at ``standard`` whatever the setting says, and the
    UI should say so rather than showing a choice that is not in force.
    """
    rows = await sessions_svc.list_sessions(db, user_subject_id=user.subject_id)
    current_id = getattr(request.state, "session_id", None)
    by_admin = user.session_policy_set_by_admin_subject_id is not None
    resolved = sessions_svc.effective_policy(user, settings)
    return SessionListOut(
        sessions=[_out(r, current_id=current_id, by_admin=by_admin) for r in rows],
        policy=sessions_svc.normalise_policy(getattr(user, "session_policy", None)),
        effective_policy=resolved.policy,
        clamped_reason=resolved.reason,
    )


@router.delete("/me/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_my_session(
    session_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
) -> None:
    """Sign one device out. Idempotent.

    Answers 404 for a session that is not this account's, so the
    endpoint says nothing about sessions belonging to anyone else.
    """
    revoked = await sessions_svc.revoke_session(
        db, session_id=session_id, user_subject_id=user.subject_id, reason="user_revoked"
    )
    if not revoked:
        raise problem(404, "not_found", "no such active session")
    await db.commit()
    await audit.log(
        action="session_revoked",
        actor_subject_id=user.subject_id,
        resource_kind="user_session",
        resource_id=session_id,
    )


class RevokeAllOut(BaseModel):
    revoked: int


@router.delete("/me/sessions", response_model=RevokeAllOut)
async def revoke_my_other_sessions(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
) -> RevokeAllOut:
    """Sign out everywhere except here.

    Deliberately spares the caller's own session: the button exists for
    "I lost a device", and answering it by also signing the person out
    of the screen they are standing in front of would make them log in
    again to confirm that they are safe.
    """
    current_id = getattr(request.state, "session_id", None)
    count = await sessions_svc.revoke_all_sessions(
        db,
        user_subject_id=user.subject_id,
        reason="user_revoked_all",
        except_session_id=current_id,
    )
    await db.commit()
    await audit.log(
        action="sessions_revoked_all",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
        metadata={"revoked": count, "kept_current": current_id is not None},
    )
    return RevokeAllOut(revoked=count)


@router.put("/me/session-policy", response_model=SessionListOut)
@limiter.limit(LOGIN_LIMIT)
async def set_my_session_policy(
    request: Request,
    body: SessionPolicyIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    audit: AuditDep,
) -> SessionListOut:
    """Choose how long a login lasts on this account.

    The new value applies to logins opened from now on. Sessions already
    open keep the deadlines they were given, which is what makes the
    setting safe to change: lengthening it cannot retroactively extend a
    session somebody else is holding, and shortening it does not silently
    strand the device you are reading this on. To apply a shorter policy
    everywhere, revoke the other sessions — the UI offers that next to
    this control for exactly that reason.
    """
    try:
        policy = sessions_svc.normalise_policy(body.policy)
    except sessions_svc.UnknownSessionPolicyError as exc:
        raise problem(
            422,
            "unknown_session_policy",
            f"policy must be one of {', '.join(SESSION_POLICIES)}",
        ) from exc

    previous = sessions_svc.normalise_policy(getattr(user, "session_policy", None))

    # Lengthening a session is the one change an attacker who has landed
    # a cookie would want to make first: it turns a twelve-hour foothold
    # into a permanent one, from inside the session they already hold.
    # So it costs the password, which a stolen cookie does not carry.
    # Shortening is free — nobody needs to be slowed down while making
    # themselves safer.
    #
    # An account with no local password (OIDC) cannot be asked for one;
    # it is allowed through rather than locked out of its own setting.
    #
    # The password is checked by ``confirm_password``, not by a bare
    # ``verify_password``: whoever holds the cookie can call this as often
    # as they like, so it gets the login's lockout and failure record.
    if _PERMISSIVENESS[policy] > _PERMISSIVENESS[previous] and user.password_hash:
        from bvphoenix.auth.password_login import confirm_password

        if not await confirm_password(
            user, request=request, password=body.current_password, audit=audit
        ):
            raise problem(
                403,
                "password_required",
                "confirm your password to make logins last longer",
            )

    user.session_policy = policy
    # Choosing for yourself clears the note that somebody else chose for
    # you: the setting is now the account holder's again.
    user.session_policy_set_by_admin_subject_id = None
    await db.commit()
    await db.refresh(user)

    await audit.log(
        action="session_policy_changed",
        actor_subject_id=user.subject_id,
        resource_kind="user",
        resource_id=user.subject_id,
        metadata={
            "from": previous,
            "to": policy,
            "by": "self",
            "loosened": _PERMISSIVENESS[policy] > _PERMISSIVENESS[previous],
        },
    )

    rows = await sessions_svc.list_sessions(db, user_subject_id=user.subject_id)
    current_id = getattr(request.state, "session_id", None)
    by_admin = user.session_policy_set_by_admin_subject_id is not None
    resolved = sessions_svc.effective_policy(user, settings)
    return SessionListOut(
        sessions=[_out(r, current_id=current_id, by_admin=by_admin) for r in rows],
        policy=policy,
        effective_policy=resolved.policy,
        clamped_reason=resolved.reason,
    )
