# ruff: noqa: F405
# Auto-split from api/patients.py on 2026-05-21.
# Section: ``sharing``. Decorators register against the
# local ``router`` below; the package __init__.py
# aggregates every child via include_router so main.py's
# wiring stays a single line.

from __future__ import annotations

from fastapi import APIRouter

from bvphoenix.api.patients._shared import *  # noqa: F403
from bvphoenix.api.sharing import (
    ShareCreateIn,
    _new_share_link,
    _share_audit_metadata,
    _validate_share_create,
    _verified_account_for,
)
from bvphoenix.middleware.audit_dependency import AuditDep
from bvphoenix.services.grants import resolve_deidentify_default, verified_account_subject

router = APIRouter()


@router.post(
    "/patients/{patient_id}/share",
    response_model=ShareLinkOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_patient_share(
    request: Request,
    patient_id: uuid.UUID,
    body: ShareCreateIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
) -> ShareLinkOut:
    _validate_share_create(body)
    # Cross-patient guard for agent tokens: the bearer must hold this
    # patient in its scoped set, otherwise even a legitimately-owned
    # token cannot mint a share-link against a foreign patient.
    enforce_agent_patient_scope(request, patient_id)
    patient = (
        await db.execute(select(Patient).where(Patient.id == patient_id))
    ).scalar_one_or_none()
    if patient is None:
        raise HTTPException(status_code=404, detail="patient not found")
    if not (
        user.is_admin
        or patient.managed_by_subject_id == user.subject_id
        or patient.self_user_subject_id == user.subject_id
    ):
        raise HTTPException(status_code=403, detail="only the owner can share")

    valid_until = None
    if body.expires_in_hours is not None:
        valid_until = datetime.now(UTC) + timedelta(hours=body.expires_in_hours)

    perms = level_to_permissions(body.access_level, download=body.download)

    grantee_id = PUBLIC_SUBJECT_ID
    if body.target.kind == "email" and body.target.email:
        grantee_id = await _verified_account_for(db, body.target.email)
    elif body.target.kind in ("org", "link_org") and body.target.org_subject_id:
        grantee_id = uuid.UUID(body.target.org_subject_id)
    elif body.target.kind == "link_public" and (body.recipient_email or "").strip():
        # A recipient who already has an account gets the grant on it, and
        # finds the record at their next login. Left on PUBLIC_SUBJECT_ID it
        # would only work through the link's own session, which is how a
        # registered delegate kept seeing "patient not found". Without a
        # verified account it stays there until the claim/bind flow
        # reattaches it.
        grantee_id = await verified_account_subject(db, body.recipient_email) or PUBLIC_SUBJECT_ID

    deidentify = await resolve_deidentify_default(
        db,
        grantor_subject_id=user.subject_id,
        grantee_subject_id=grantee_id,
        explicit=body.deidentify,
    )

    grant = Grant(
        resource_kind="patient",
        resource_id=patient.id,
        grantor_subject_id=user.subject_id,
        grantee_subject_id=grantee_id,
        permissions=perms,
        conditions={"scope": body.target.kind},
        valid_until=valid_until,
        deidentify=deidentify,
        purpose=body.label or f"{body.access_level} access to Health Record",
    )
    db.add(grant)
    await db.flush()

    link: ShareLink | None = None
    generated_password: str | None = None
    if body.target.kind in ("link_public", "link_org"):
        link, generated_password = _new_share_link(grant, body)
        db.add(link)

    await db.commit()
    await db.refresh(grant)
    if link is not None:
        await db.refresh(link)
    await audit.log(
        action="share_create",
        actor_subject_id=user.subject_id,
        resource_kind="patient",
        resource_id=patient.id,
        metadata=_share_audit_metadata(grant, link, body),
    )

    if link is not None:
        return _link_out(link, grant, generated_password=generated_password)

    return ShareLinkOut(
        id=str(grant.id),
        token="",
        url="",
        label=body.label,
        permissions=list(grant.permissions),
        expires_at=grant.valid_until.isoformat() if grant.valid_until else None,
        revoked=False,
        use_count=0,
        max_uses=None,
        requires_password=False,
        created_at=grant.created_at.isoformat(),
    )
