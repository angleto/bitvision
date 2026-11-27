# ruff: noqa: F405
# Auto-split from api/patients.py on 2026-05-21.
# Section: ``contacts``. Decorators register against the
# local ``router`` below; the package __init__.py
# aggregates every child via include_router so main.py's
# wiring stays a single line.

from __future__ import annotations

from fastapi import APIRouter

from bvphoenix.api.patients import _shared  # for runtime access
from bvphoenix.api.patients._shared import *  # noqa: F403

router = APIRouter()


async def _require_contact_owner(db, *, user, patient) -> None:
    """Refuse a caller who may read this patient but not write its contacts.

    Owner only, the same action ``/delegate`` and ``/undelegate`` below
    require: a contact carries the delegation pointers, so writing one is
    managing who can reach the record. These routes used to admit anyone
    holding ``read:metadata``, so a viewer grant or a share-link visitor
    could add, edit and remove contacts and revoke a delegation with
    ``revoke_delegation=true``.

    Runs after ``_get_patient_or_404``, which each route still calls
    itself (the cross-patient guard test reads the route bodies): somebody
    who cannot read the patient got 404 there, as everywhere else.
    Somebody who can read it already knows it exists, and gets a 403 with
    a stable slug instead of being told the record they are looking at
    was not found.
    """
    if not await can_patient(db, user=user, action=DELETE, patient=patient):
        raise problem(
            403,
            "contacts_owner_only",
            "only the owner of this health record can change its contacts",
        )


# ``uq_patient_contacts_patient_email`` (alembic 0049) is what actually
# forbids two contacts sharing a mailbox on one patient; this turns the
# resulting IntegrityError into the stable code the UI branches on.
# Anything else that violates integrity is re-raised untouched: guessing
# at an unrelated constraint would report the wrong cause.
_CONTACT_EMAIL_UNIQUE_INDEX = "uq_patient_contacts_patient_email"


def _contact_email_conflict(exc: Exception, email: str | None) -> Exception:
    if _CONTACT_EMAIL_UNIQUE_INDEX not in str(getattr(exc, "orig", exc)):
        return exc
    return problem(
        409,
        "contact_email_duplicate",
        "this health record already has a contact with that email address",
        extra={"email": email} if email else None,
    )


@router.get(
    "/patients/{patient_id}/contacts",
    response_model=list[PatientContact],
)
async def list_patient_contacts(
    request: Request,
    patient_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User | None, Depends(optional_user)],
) -> list[PatientContact]:
    """Return every contact attached to a patient.

    Read-only, ``patient:read`` scope (or human visibility on the
    fascicolo) is enough. Primary contact appears first.
    """
    patient = await _get_patient_or_404(db, patient_id, user, request)
    return await _load_patient_contacts(db, patient.id)


@router.post(
    "/patients/{patient_id}/contacts",
    response_model=PatientContact,
    status_code=status.HTTP_201_CREATED,
)
async def create_patient_contact(
    request: Request,
    patient_id: uuid.UUID,
    body: ContactCreateIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
) -> PatientContact:
    """Append a single contact. Atomic ergonomic wrapper around the
    replace-all semantics on ``update_patient.contacts``."""
    enforce_agent_scope(request, "patient:write")
    patient = await _get_patient_or_404(db, patient_id, user, request)
    await _require_contact_owner(db, user=user, patient=patient)
    from bvphoenix.services import patient_contacts as svc

    try:
        row = await svc.create_contact(
            db,
            patient_id=patient.id,
            label=body.label,
            relationship=body.relationship,
            email=body.email,
            phone=body.phone,
            notes=body.notes,
            is_primary=body.is_primary,
            consent_to_contact=body.consent_to_contact,
        )
        await _record_contact_change(
            db,
            patient=patient,
            user=user,
            request=request,
            contact_id=row.id,
            payload=svc.to_versioning_payload(row),
            message="[contact] add",
        )
        await db.commit()
    except sqlalchemy_exc.IntegrityError as exc:
        await db.rollback()
        raise _contact_email_conflict(exc, svc.normalise_email(body.email)) from exc
    await db.refresh(row)
    await audit.log(
        action="patient_contact_create",
        actor_subject_id=user.subject_id,
        resource_kind="patient_contact",
        resource_id=row.id,
        metadata={"patient_id": str(patient.id)},
    )
    return PatientContact(**svc.to_pydantic_dict(row))


async def _record_contact_change(
    db: AsyncSession,
    *,
    patient,
    user: User,
    request: Request,
    contact_id: uuid.UUID,
    payload: dict | None,
    message: str,
) -> None:
    """Put a contact change on the patient's version chain.

    Contacts used to be the one part of the fascicolo that changed
    without leaving a commit, which cost two things. The history did not
    show who touched the contact list — including an agent, whose writes
    are supposed to be visibly attributed. And the patient ETag never
    moved, so a client holding a stale read could PATCH the patient with
    a valid If-Match and quietly overwrite a contact change it had never
    seen. ``_shared._patient_versioning_payload`` already said contacts
    were "versioned by their own commits"; this is that sentence coming
    true.

    The payload is value-free by construction — see
    ``services.patient_contacts.to_versioning_payload`` for why the
    third party's details deliberately stay out of an append-only
    store. ``payload=None`` records a delete.

    Commits after the mutation and before the caller's own commit, so
    the two land in one transaction.
    """
    await record_versioned_change(
        db,
        patient=patient,
        user=user,
        request=request,
        entity_kind="patient_contact",
        entity_id=contact_id,
        payload=payload,
        message=message,
    )


@router.patch(
    "/patients/{patient_id}/contacts/{contact_id}",
    response_model=PatientContact,
)
async def patch_patient_contact(
    request: Request,
    patient_id: uuid.UUID,
    contact_id: uuid.UUID,
    body: ContactUpdateIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
) -> PatientContact:
    """Edit one contact in place. ``is_primary=True`` demotes any
    other primary on the same patient atomically."""
    enforce_agent_scope(request, "patient:write")
    patient = await _get_patient_or_404(db, patient_id, user, request)
    await _require_contact_owner(db, user=user, patient=patient)
    from bvphoenix.services import patient_contacts as svc

    fields = body.model_dump(exclude_unset=True)
    try:
        row = await svc.update_contact(
            db, patient_id=patient.id, contact_id=contact_id, fields=fields
        )
        if row is None:
            raise HTTPException(status_code=404, detail="contact not found")
        await _record_contact_change(
            db,
            patient=patient,
            user=user,
            request=request,
            contact_id=row.id,
            payload=svc.to_versioning_payload(row),
            message=f"[contact] edit ({', '.join(sorted(fields.keys())) or 'no-op'})",
        )
        await db.commit()
    except sqlalchemy_exc.IntegrityError as exc:
        await db.rollback()
        raise _contact_email_conflict(exc, svc.normalise_email(fields.get("email"))) from exc
    await db.refresh(row)
    await audit.log(
        action="patient_contact_update",
        actor_subject_id=user.subject_id,
        resource_kind="patient_contact",
        resource_id=row.id,
        metadata={
            "patient_id": str(patient.id),
            "fields_updated": sorted(fields.keys()),
        },
    )
    return PatientContact(**svc.to_pydantic_dict(row))


@router.delete(
    "/patients/{patient_id}/contacts/{contact_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_patient_contact(
    request: Request,
    patient_id: uuid.UUID,
    contact_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
    revoke_delegation: bool = False,
) -> Response:
    """Remove one contact.

    A contact holding a live delegation is refused with the stable code
    ``delegation_active`` unless ``revoke_delegation=true`` is passed,
    which drops the grant and the contact together. Two calls exist
    rather than one because removing somebody from the contact list
    while they keep a working grant would hide their access from the
    only screen that shows it — so the caller has to say out loud that
    the access goes too. Revoking on its own is still
    ``DELETE /api/patients/{id}/contacts/{cid}/delegate``.
    """
    enforce_agent_scope(request, "patient:write")
    patient = await _get_patient_or_404(db, patient_id, user, request)
    await _require_contact_owner(db, user=user, patient=patient)
    from bvphoenix.services import patient_contacts as svc

    outcome = await svc.delete_contact(
        db,
        patient_id=patient.id,
        contact_id=contact_id,
        revoke_delegation=revoke_delegation,
    )
    if not outcome.deleted:
        if outcome.code == "not_found":
            raise problem(404, "not_found", "contact not found")
        raise problem(
            409,
            "delegation_active",
            "this contact holds an active delegation on the health record; "
            "retry with revoke_delegation=true to remove both, or revoke it "
            "separately first",
            extra={"contact_id": str(contact_id)},
        )
    await _record_contact_change(
        db,
        patient=patient,
        user=user,
        request=request,
        contact_id=contact_id,
        payload=None,
        message=(
            "[contact] remove (delegation revoked)"
            if outcome.revoked_delegation
            else "[contact] remove"
        ),
    )
    await db.commit()
    await audit.log(
        action="patient_contact_delete",
        actor_subject_id=user.subject_id,
        resource_kind="patient_contact",
        resource_id=contact_id,
        metadata={
            "patient_id": str(patient.id),
            "revoked_delegation": outcome.revoked_delegation,
        },
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/patients/{patient_id}/contacts/{contact_id}/delegate",
    response_model=ContactDelegateOut,
    status_code=status.HTTP_201_CREATED,
)
async def delegate_contact(
    request: Request,
    patient_id: uuid.UUID,
    contact_id: str,
    body: ContactDelegateIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
) -> ContactDelegateOut:
    """Promote a ``Patient.contacts`` entry to a fascicolo delegate.

    The contact must already exist on the patient — operators add
    contacts via the regular ``PATCH /patients/{id}`` endpoint. Once
    promoted, the contact's row carries ``delegation_*`` pointers and
    the delegate can claim a real account via the share link.
    """
    from bvphoenix.services import patient_delegation as svc

    patient = await _get_patient_or_404(db, patient_id, user, request, action=DELETE)

    if body.password and body.autogen_password:
        raise HTTPException(
            status_code=400,
            detail="password and autogen_password are mutually exclusive",
        )

    try:
        result = await svc.promote_contact_to_delegate(
            db,
            patient=patient,
            contact_id=contact_id,
            user=user,
            access_level=body.access_level,
            expires_in_hours=body.expires_in_hours,
            autogen_password=body.autogen_password,
            explicit_password=body.password,
        )
    except svc.ContactNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except svc.AlreadyDelegatedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except svc.InvalidLevelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    base = str(request.base_url).rstrip("/")
    share_url = f"{base}/share/{result.share_link_token}"

    await audit.log(
        action="patient_contact_delegate",
        actor_subject_id=user.subject_id,
        resource_kind="patient",
        resource_id=patient.id,
        metadata={
            "contact_id": result.contact_id,
            "share_link_id": result.share_link_id,
            "access_level": result.delegation_level,
        },
    )

    return ContactDelegateOut(
        contact_id=result.contact_id,
        delegation_subject_id=result.subject_id,
        delegation_share_link_id=result.share_link_id,
        delegation_share_link_token=result.share_link_token,
        delegation_level=result.delegation_level,
        expires_at=result.expires_at.isoformat() if result.expires_at else None,
        recipient_has_account=result.recipient_has_account,
        recipient_email=result.recipient_email,
        generated_password=result.generated_password,
        share_url=share_url,
    )


@router.delete(
    "/patients/{patient_id}/contacts/{contact_id}/delegate",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_contact_delegate(
    request: Request,
    patient_id: uuid.UUID,
    contact_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    audit: AuditDep,
) -> None:
    """Revoke an active delegation. The contact stays on the row as
    informational; only the ``delegation_*`` pointers + the underlying
    Grant disappear. The delegate's existing claimed account (if any)
    is untouched — they just lose access to this fascicolo.
    """
    from bvphoenix.services import patient_delegation as svc

    patient = await _get_patient_or_404(db, patient_id, user, request, action=DELETE)
    try:
        await svc.revoke_contact_delegation(db, patient=patient, contact_id=contact_id)
    except svc.ContactNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    await audit.log(
        action="patient_contact_delegate_revoke",
        actor_subject_id=user.subject_id,
        resource_kind="patient",
        resource_id=patient.id,
        metadata={"contact_id": contact_id},
    )
