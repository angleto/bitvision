"""Permission resolution mirroring authorization.md §5.

**Trust boundary (2026-04-17)**: as of migration ``0009_rls_policies``
the authoritative access check lives in PostgreSQL Row-Level Security.
The functions below (``can``, ``visible_studies_filter``, …) are kept
as *belt-and-braces* — they run the same predicates at the application
layer so:

* routes can return meaningful ``403`` responses (RLS just returns
  empty result sets or raises opaque errors on ``WITH CHECK`` failures),
* the app-level query still filters the working set efficiently using
  indices it controls, even when the DB planner can't push the RLS
  predicate down cleanly,
* a regression that disables RLS — accidentally or in test tooling —
  does not immediately become a data leak.

If you change a predicate here, mirror it in ``0009_rls_policies`` (or
a follow-up migration). If you change RLS, mirror it here. Divergence
is a bug: fail closed in both places.

See ``docs/security-rls.md`` for the bypass strategy and how to add
RLS to new tables.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, Request
from sqlalchemy import ColumnElement, Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from bvphoenix.auth.assistant_reach import assistant_patients, within_assistant_reach
from bvphoenix.auth.deps import enforce_agent_patient_scope
from bvphoenix.config import get_settings
from bvphoenix.db.models import (
    Document,
    Folder,
    Grant,
    ImagingStudy,
    Job,
    Membership,
    Patient,
    Subject,
    User,
)
from bvphoenix.services.deidentify import should_deidentify


def platform_owner_subject_id() -> uuid.UUID:
    """Return the UUID of the OpenData PLATFORM_OWNER subject.

    Configurable via ``BVP_PLATFORM_OWNER_SUBJECT_ID``; defaults to a
    well-known sentinel UUID that migration ``0036_platform_owner_subject``
    seeds. Resources owned by this subject are the OpenData public
    dataset: read-only for all authenticated users, write-only for the
    platform identity itself.
    """
    return uuid.UUID(get_settings().platform_owner_subject_id)


def get_or_create_platform_owner_subject(session: Session) -> Subject:
    """Return the Subject row for the platform-owner sentinel.

    The row is seeded by the bootstrap migration ``0036``; if it is
    missing (fresh dev DB) it is created. Real prod always has it. Shared
    by both the radiology (``services.public_dataset``) and pathology
    (``services.public_pathology``) public-dataset importers so the
    get-or-create logic lives in exactly one place. Sync-only — the
    importers build on the sync ingest path.
    """
    owner_id = platform_owner_subject_id()
    row = session.execute(select(Subject).where(Subject.id == owner_id)).scalar_one_or_none()
    if row is not None:
        return row
    row = Subject(id=owner_id, kind="system")
    session.add(row)
    session.flush()
    return row


def is_platform_owner(user: User | None) -> bool:
    """True iff ``user`` is the synthetic platform-owner subject.

    The platform-owner subject never logs in via the normal auth path
    (it has no email / password / OIDC binding). This check exists so
    that internal services that act on behalf of OpenData can produce a
    User-shaped object with ``subject_id == platform_owner_subject_id``
    and have ``can()`` recognise their authority.
    """
    if user is None:
        return False
    return user.subject_id == platform_owner_subject_id()


def _share_scope(user: User | None) -> Grant | None:
    """Return the share-link grant pinned on ``user``, if any.

    Synthetic users minted by ``optional_user`` for share-link sessions
    carry the originating grant on a transient ``_share_grant`` attribute
    so visibility / permission checks can narrow strictly to that grant.
    Without this narrowing every share-link session — all of which share
    the synthetic ``PUBLIC_SUBJECT_ID`` — would see resources granted by
    any active link, a cross-patient leak.
    """
    if user is None:
        return None
    return getattr(user, "_share_grant", None)


# Permission verbs (authorization.md §1).
READ_METADATA = "read:metadata"
READ_PIXELS = "read:pixels"
READ_ANNOTATIONS = "read:annotations"
WRITE_ANNOTATIONS = "write:annotations"
WRITE_REPORT = "write:report"
RUN_LLM = "run:llm"
DOWNLOAD_DICOM = "download:dicom"
DOWNLOAD_DERIVATIVE = "download:derivative"
# Shared-link download of non-DICOM artifacts (reports, patient documents).
# Granted when a share link is created with ``download=True``; checked by
# the shared-link download endpoints in ``api/sharing.py``.
SHARED_DOWNLOAD = "download:derivative"
SHARE = "share"
SHARE_DELEGATE = "share:delegate"
# Patient inbound inbox (api/inbox.py): manage the capability addresses
# and accept/reject staged items into the fascicolo. Owner-level by
# construction (member of ALL_PERMS, never of PUBLIC_READ_PERMS); the
# inbox endpoints additionally refuse share-link sessions outright —
# a delegated viewer must not triage what enters the record.
REVIEW_INBOX = "review:inbox"
# Review the public-contribution quarantine (api/contributions.py): accept /
# reject studies offered to the OpenData library. PLATFORM-level (not a
# per-patient grant, so it is NOT in ALL_PERMS): publishing PHI-bearing imaging
# to the public web is irreversible and human-only — gated on admin today, a
# dedicated reviewer role later.
REVIEW_PUBLIC_CONTRIBUTION = "review:contributions"
PUBLISH = "publish"
LIST_FOR_SALE = "list:for_sale"
TRANSFER_OWNERSHIP = "transfer:ownership"
# Deletes material inside a record: documents, studies, folders.
DELETE = "delete"
# Deletes the record itself. Apart from ``DELETE`` because a manager holds
# that one and must not be able to erase everything, the holder's own
# access included.
ERASE_RECORD = "erase:record"
COMMERCIAL_USE = "commercial:use"

PUBLIC_READ_PERMS: frozenset[str] = frozenset({READ_METADATA, READ_PIXELS, READ_ANNOTATIONS})
ALL_PERMS: frozenset[str] = frozenset(
    {
        READ_METADATA,
        READ_PIXELS,
        READ_ANNOTATIONS,
        WRITE_ANNOTATIONS,
        WRITE_REPORT,
        RUN_LLM,
        DOWNLOAD_DICOM,
        DOWNLOAD_DERIVATIVE,
        SHARE,
        SHARE_DELEGATE,
        REVIEW_INBOX,
        PUBLISH,
        LIST_FOR_SALE,
        TRANSFER_OWNERSHIP,
        DELETE,
        ERASE_RECORD,
    }
)
# What a session opened from a link never does, whatever level the link
# carries: a link can be forwarded, so whoever holds it is not known. What
# they write is a proposal the holder reviews, never a change made straight
# into the record. The level applies in full once the person attaches the
# link to an account.
NOT_FROM_A_LINK: frozenset[str] = frozenset({SHARE, SHARE_DELEGATE, DELETE, WRITE_REPORT})


async def principal_set(db: AsyncSession, user: User | None) -> set[uuid.UUID]:
    """Subject ids that grants matched against ``user`` can target —
    self plus every org / group they belong to. Empty for anonymous."""
    if user is None:
        return set()
    rows = await db.execute(
        select(Membership.parent_subject_id).where(Membership.subject_id == user.subject_id)
    )
    return {user.subject_id, *(r[0] for r in rows.all())}


def _uploaded_by(user: User, study: ImagingStudy) -> bool:
    """Whether ``study`` is ``user``'s own: theirs, and in no health record.

    Once it is in a record the record decides, for whoever uploaded it as
    for anybody else. Uploading used to keep every power over the study
    for good, so a relative whose access had been taken away could still
    open it, share it and publish it.
    """
    return study.patient_id is None and study.owner_subject_id == user.subject_id


async def effective_permissions_on_study(
    db: AsyncSession, *, user: User | None, study: ImagingStudy
) -> frozenset[str]:
    perms: set[str] = set()
    if study.is_public:
        perms |= PUBLIC_READ_PERMS
    # OpenData ownership: PLATFORM_OWNER-owned studies are read-only for
    # every authenticated reader. Same effect as is_public for read; write
    # actions are blocked unless the caller IS the platform owner (below).
    is_opendata = study.owner_subject_id == platform_owner_subject_id()
    if user is None:
        return frozenset(perms)
    reach = assistant_patients(user)
    if reach is not None and (study.patient_id is None or study.patient_id not in reach):
        return frozenset()
    if is_opendata and not is_platform_owner(user):
        # Read-only access to OpenData for all authenticated users.
        perms |= PUBLIC_READ_PERMS
    if user.is_admin or (is_opendata and is_platform_owner(user)) or _uploaded_by(user, study):
        # is_admin keeps full power (incl. on OpenData) so a designated
        # human curator can run the platform; PLATFORM_OWNER acting as
        # itself also enters this branch.
        return ALL_PERMS
    share = _share_scope(user)
    if share is not None:
        # Share session: only honor the grant that minted the JWT, and
        # only when the study is in scope (direct study grant, or a
        # patient grant whose patient owns this study).
        if (share.resource_kind == "study" and share.resource_id == study.id) or (
            share.resource_kind == "patient"
            and study.patient_id is not None
            and study.patient_id == share.resource_id
        ):
            perms.update(share.permissions)
        return frozenset(perms - NOT_FROM_A_LINK)
    # A study in a record follows the record: its holder has every power
    # over a study a relative uploaded, and a delegate has the ones of
    # their level.
    if study.patient_id is not None:
        patient = await db.get(Patient, study.patient_id)
        if patient is not None:
            perms |= await effective_permissions_on_patient(db, user=user, patient=patient)
    principals = await principal_set(db, user)
    now = datetime.now(UTC)
    rows = await db.execute(
        select(Grant.permissions).where(
            Grant.resource_kind == "study",
            Grant.resource_id == study.id,
            Grant.grantee_subject_id.in_(principals),
            Grant.revoked_at.is_(None),
            Grant.valid_from <= now,
            or_(Grant.valid_until.is_(None), Grant.valid_until >= now),
        )
    )
    for (granted,) in rows.all():
        perms.update(granted)
    return frozenset(perms)


async def can(db: AsyncSession, *, user: User | None, action: str, study: ImagingStudy) -> bool:
    return action in await effective_permissions_on_study(db, user=user, study=study)


async def identifiers_hidden_for(
    db: AsyncSession, *, user: User | None, study: ImagingStudy
) -> bool:
    """Whether the DICOM files of ``study`` reach ``user`` with the patient's
    identifiers removed.

    Decided from the grants the reader holds and not from how they signed in.
    The former check read the grant from the ``Authorization`` header only, so
    a share made with the name hidden was honoured for that one kind of
    session and served in clear both to the cookie session the web app uses
    and to a recipient whose share is attached to their account.

    A reader who also holds a grant that shows the identifiers (a relative
    with delegated access) keeps seeing them. Covers the DICOM files only:
    reports and documents carry whatever their authors wrote in them.
    """
    if should_deidentify(None, study):
        return True
    if user is None or user.is_admin or _uploaded_by(user, study):
        return False
    share = _share_scope(user)
    if share is not None:
        return bool(share.deidentify)
    if study.patient_id is not None:
        patient = await db.get(Patient, study.patient_id)
        if patient is not None and holds_record(user, patient):
            return False
    study_grants = and_(Grant.resource_kind == "study", Grant.resource_id == study.id)
    in_scope = (
        study_grants
        if study.patient_id is None
        else or_(
            study_grants,
            and_(Grant.resource_kind == "patient", Grant.resource_id == study.patient_id),
        )
    )
    now = datetime.now(UTC)
    rows = await db.execute(
        select(Grant.deidentify).where(
            in_scope,
            Grant.grantee_subject_id.in_(await principal_set(db, user)),
            Grant.revoked_at.is_(None),
            Grant.valid_from <= now,
            or_(Grant.valid_until.is_(None), Grant.valid_until >= now),
        )
    )
    hidden = list(rows.scalars())
    return bool(hidden) and all(hidden)


def _active_grant_subqueries(principals: set[uuid.UUID]) -> tuple[Select, Select]:
    """The study-id and patient-id subqueries of grants currently active for
    ``principals`` (un-revoked, inside the validity window). Shared by
    ``visible_studies_filter`` (the auth boundary) and the ``shared`` scope so
    the two never drift."""
    now = datetime.now(UTC)
    active = (
        Grant.revoked_at.is_(None),
        Grant.valid_from <= now,
        or_(Grant.valid_until.is_(None), Grant.valid_until >= now),
        Grant.grantee_subject_id.in_(principals),
    )
    study_subq = select(Grant.resource_id).where(Grant.resource_kind == "study", *active)
    patient_subq = select(Grant.resource_id).where(Grant.resource_kind == "patient", *active)
    return study_subq, patient_subq


async def visible_studies_filter(db: AsyncSession, user: User | None) -> Select:
    """Build a SELECT on ImagingStudy filtered to rows ``user`` can read.

    Listing endpoints must base their query on the return value of this
    function; never query ImagingStudy directly.
    """
    base = select(ImagingStudy)
    if user is None:
        return base.where(ImagingStudy.is_public.is_(True))
    reach = assistant_patients(user)
    if reach is not None:
        base = base.where(ImagingStudy.patient_id.in_(reach))
    if user.is_admin:
        return base
    # Share-link session: strictly scope to the resource of the grant
    # that minted the JWT — not every active grant pointing at PUBLIC.
    share = _share_scope(user)
    if share is not None:
        if share.resource_kind == "patient":
            return base.where(ImagingStudy.patient_id == share.resource_id)
        if share.resource_kind == "study":
            return base.where(ImagingStudy.id == share.resource_id)
        # Unknown share kind for studies — fail closed.
        return base.where(ImagingStudy.id.is_(None))
    principals = await principal_set(db, user)
    grant_subq, patient_grant_subq = _active_grant_subqueries(principals)
    return base.where(
        or_(
            ImagingStudy.is_public.is_(True),
            # OpenData: every authenticated reader sees PLATFORM_OWNER-owned
            # studies regardless of grant. Read-only access enforced in
            # effective_permissions_on_study + can_*.
            ImagingStudy.owner_subject_id == platform_owner_subject_id(),
            and_(
                ImagingStudy.patient_id.is_(None),
                ImagingStudy.owner_subject_id == user.subject_id,
            ),
            ImagingStudy.id.in_(grant_subq),
            ImagingStudy.patient_id.in_(patient_grant_subq),
            ImagingStudy.patient_id.in_(select(Patient.id).where(_held_by(user))),
        )
    )


def apply_scope_filter(query: Select, scope: str | None, user: User | None) -> Select:
    """AND-restrict ``query`` to the user-selected scope.

    Sits *on top of* ``visible_studies_filter`` (which is the auth
    boundary). This helper is purely a UX filter — it can only
    *narrow* the auth-allowed set, never widen it. Unknown / None /
    'all' is a no-op.

    Scopes:
    * ``all`` (default): no additional filter; same set as
      ``visible_studies_filter``.
    * ``public``: studies marked is_public=True OR owned by the
      platform-owner (OpenData library). Useful when the user wants
      to explore the curated public dataset without their own private
      uploads.
    * ``mine``: studies owned by the calling user. Anonymous / share
      -link sessions match nothing under this scope.
    """
    if scope in (None, "all"):
        return query
    if scope == "public":
        return query.where(
            or_(
                ImagingStudy.is_public.is_(True),
                ImagingStudy.owner_subject_id == platform_owner_subject_id(),
            )
        )
    if scope == "mine":
        if user is None or user.subject_id is None:
            # Anonymous or system caller has no "own" studies — return
            # a clause that matches nothing rather than erroring.
            return query.where(ImagingStudy.id.is_(None))
        return query.where(ImagingStudy.owner_subject_id == user.subject_id)
    # Unknown scope value: degrade to no-op rather than 400 so a stale
    # FE deploy does not break the page. The OpenAPI Literal type is
    # the enforcement boundary for new callers.
    return query


async def narrow_to_scope(
    db: AsyncSession, query: Select, scope: str | None, user: User | None
) -> Select:
    """Async scope narrowing that also supports ``shared``.

    ``all`` / ``public`` / ``mine`` delegate to the sync
    :func:`apply_scope_filter`; ``shared`` adds the studies visible to
    ``user`` ONLY through an active grant — not owned by them, not public,
    not the OpenData library — the "shared with me" set the visual-search
    scope selector offers. Like ``apply_scope_filter`` it can only NARROW the
    auth-allowed set (it AND-restricts a query already passed through
    ``visible_studies_filter``), never widen it."""
    if scope != "shared":
        return apply_scope_filter(query, scope, user)
    if user is None or user.subject_id is None:
        # Anonymous / share-link sessions have no "shared with me" set.
        return query.where(ImagingStudy.id.is_(None))
    principals = await principal_set(db, user)
    study_subq, patient_subq = _active_grant_subqueries(principals)
    return query.where(
        and_(
            or_(
                ImagingStudy.id.in_(study_subq),
                ImagingStudy.patient_id.in_(patient_subq),
            ),
            ImagingStudy.owner_subject_id != user.subject_id,
            ImagingStudy.owner_subject_id != platform_owner_subject_id(),
            ImagingStudy.is_public.is_(False),
        )
    )


# ---- Patient-level permissions ----


def holds_record(user: User, patient: Patient) -> bool:
    """Whether ``user`` is a holder of this record: the person managing it,
    or the patient themselves.

    The one place that says so. Everything else asks for a permission
    (``can_patient``), which a delegate may also hold; a comparison of
    ``managed_by_subject_id`` written in a route is how a manager came to
    be promised "sharing and deletion" and refused both.
    """
    return _share_scope(user) is None and user.subject_id in (
        patient.managed_by_subject_id,
        patient.self_user_subject_id,
    )


def _held_by(user: User) -> ColumnElement[bool]:
    """``holds_record`` as a condition on ``Patient``."""
    return or_(
        Patient.managed_by_subject_id == user.subject_id,
        Patient.self_user_subject_id == user.subject_id,
    )


async def effective_permissions_on_patient(
    db: AsyncSession, *, user: User | None, patient: Patient
) -> frozenset[str]:
    if user is None:
        return frozenset()
    reach = assistant_patients(user)
    if reach is not None and patient.id not in reach:
        return frozenset()
    if user.is_admin:
        return ALL_PERMS
    # OpenData patient: read-only for any authenticated user; full
    # power only for the PLATFORM_OWNER identity.
    if patient.managed_by_subject_id == platform_owner_subject_id():
        if is_platform_owner(user):
            return ALL_PERMS
        return PUBLIC_READ_PERMS
    # Share-link session: only the grant that minted the JWT applies,
    # and only when its resource matches the patient being checked.
    share = _share_scope(user)
    if share is not None:
        if share.resource_kind == "patient" and share.resource_id == patient.id:
            return frozenset(share.permissions) - NOT_FROM_A_LINK
        return frozenset()
    if holds_record(user, patient):
        return ALL_PERMS
    principals = await principal_set(db, user)
    if not principals:
        return frozenset()
    now = datetime.now(UTC)
    rows = await db.execute(
        select(Grant.permissions).where(
            Grant.resource_kind == "patient",
            Grant.resource_id == patient.id,
            Grant.grantee_subject_id.in_(principals),
            Grant.revoked_at.is_(None),
            Grant.valid_from <= now,
            or_(Grant.valid_until.is_(None), Grant.valid_until >= now),
        )
    )
    perms: set[str] = set()
    for (granted,) in rows.all():
        perms.update(granted)
    return frozenset(perms)


def reads_people(user: User | None, patient: Patient) -> bool:
    """Whether the people around a record are shown to this reader.

    The contacts of a record are other people's names, addresses and roles.
    Whoever was let in by name may know who else is; a visitor holding a link,
    or anybody reading a public record, is given the clinical material and not
    the family's address book.
    """
    if user is None or _share_scope(user) is not None:
        return False
    is_public = patient.managed_by_subject_id == platform_owner_subject_id()
    return not is_public or user.is_admin or is_platform_owner(user)


async def can_patient(
    db: AsyncSession, *, user: User | None, action: str, patient: Patient
) -> bool:
    return action in await effective_permissions_on_patient(db, user=user, patient=patient)


async def require_on_patient(
    db: AsyncSession, *, user: User | None, patient: Patient, action: str
) -> None:
    """Refuse a caller who may not ``action`` on this record.

    Somebody who cannot even read it is told it does not exist; somebody
    who can is told, with a stable slug, that their access does not cover
    this.
    """
    # Local: ``middleware`` imports ``auth``, which this module needs.
    from bvphoenix.middleware.problem_details import problem

    held = await effective_permissions_on_patient(db, user=user, patient=patient)
    if READ_METADATA not in held:
        raise HTTPException(status_code=404, detail="patient not found")
    if action not in held:
        raise problem(
            403,
            "access_level_too_low",
            "your access to this health record does not include this action",
            extra={"required": action},
        )


async def writes_directly(db: AsyncSession, *, user: User, patient: Patient) -> bool:
    """Whether a clinical change by ``user`` goes straight into the record,
    rather than onto a consultation branch the holder reviews."""
    return await can_patient(db, user=user, action=WRITE_REPORT, patient=patient)


async def subject_writes_record(
    db: AsyncSession, *, subject_id: uuid.UUID, patient_id: uuid.UUID
) -> bool:
    """:func:`writes_directly` for work done on behalf of a subject, outside
    a request. The library's own subject has no account, yet holds its
    records."""
    patient = await db.get(Patient, patient_id)
    if patient is None:
        return False
    if subject_id in (patient.managed_by_subject_id, patient.self_user_subject_id):
        return True
    user = (
        await db.execute(select(User).where(User.subject_id == subject_id))
    ).scalar_one_or_none()
    return user is not None and await writes_directly(db, user=user, patient=patient)


async def get_patient_or_404(
    db: AsyncSession,
    *,
    patient_id: uuid.UUID,
    user: User | None,
    request: Request,
    action: str = READ_METADATA,
) -> Patient:
    """Load a patient row + run the layered access checks.

    Returns the row when the caller is authorised to ``action`` on
    that patient. Raises ``HTTPException(404)`` for any of:

    * patient does not exist;
    * caller is an agent token whose scope does not include this
      patient (``enforce_agent_patient_scope`` raises 403, which we
      convert via the layered ordering — but we deliberately keep
      the agent-403 path so a leaked token cannot enumerate patient
      ids via 404 timing);
    * human caller without ``action`` on the patient.

    Provides the same shape as the private ``_get_patient_or_404`` in
    ``api.patients`` so any new endpoint that wants the same gate has
    a single shared entry point.
    """
    patient = (
        await db.execute(select(Patient).where(Patient.id == patient_id))
    ).scalar_one_or_none()
    if patient is None:
        raise HTTPException(status_code=404, detail="patient not found")
    enforce_agent_patient_scope(request, patient.id)
    if not await can_patient(db, user=user, action=action, patient=patient):
        raise HTTPException(status_code=404, detail="patient not found")
    return patient


async def visible_patients_filter(db: AsyncSession, user: User | None) -> Select:
    """Build a SELECT on Patient filtered to rows ``user`` can see."""
    base = select(Patient)
    if user is None:
        # Patients are never anonymous-accessible
        return base.where(Patient.id.is_(None))
    reach = assistant_patients(user)
    if reach is not None:
        base = base.where(Patient.id.in_(reach))
    if user.is_admin:
        return base
    share = _share_scope(user)
    if share is not None:
        if share.resource_kind == "patient":
            return base.where(Patient.id == share.resource_id)
        # ImagingStudy-level share doesn't surface a patient on the list page.
        return base.where(Patient.id.is_(None))
    principals = await principal_set(db, user)
    now = datetime.now(UTC)
    grant_subq = select(Grant.resource_id).where(
        Grant.resource_kind == "patient",
        Grant.revoked_at.is_(None),
        Grant.valid_from <= now,
        or_(Grant.valid_until.is_(None), Grant.valid_until >= now),
        Grant.grantee_subject_id.in_(principals),
    )
    return base.where(
        or_(
            _held_by(user),
            Patient.id.in_(grant_subq),
            # OpenData patients are visible to every authenticated user.
            Patient.managed_by_subject_id == platform_owner_subject_id(),
        )
    )


# ---- Folder-level permissions ----


async def can_access_folder(db: AsyncSession, *, user: User | None, folder_id: uuid.UUID) -> bool:
    """True iff ``user`` can read ``folder_id``.

    Cascade rules (matches the grants materialised on
    ``POST /folders/{id}/share``):

    * admin → yes;
    * owner of the folder → yes;
    * direct grant on the folder (``resource_kind='folder'``) → yes;
    * folder is patient-scoped and user has a grant on the patient
      (or manages / is the patient) → yes.
    """
    if user is None:
        return False
    folder = (await db.execute(select(Folder).where(Folder.id == folder_id))).scalar_one_or_none()
    if folder is None:
        return False
    reach = assistant_patients(user)
    if reach is not None and (folder.patient_id is None or folder.patient_id not in reach):
        return False
    if user.is_admin or folder.owner_subject_id == user.subject_id:
        return True
    principals = await principal_set(db, user)
    if not principals:
        return False
    now = datetime.now(UTC)
    # Direct grant on the folder
    direct = await db.execute(
        select(Grant.id).where(
            Grant.resource_kind == "folder",
            Grant.resource_id == folder.id,
            Grant.grantee_subject_id.in_(principals),
            Grant.revoked_at.is_(None),
            Grant.valid_from <= now,
            or_(Grant.valid_until.is_(None), Grant.valid_until >= now),
        )
    )
    if direct.first() is not None:
        return True
    # Patient-scoped folder: patient-level grant cascades in.
    if folder.patient_id is not None:
        patient = (
            await db.execute(select(Patient).where(Patient.id == folder.patient_id))
        ).scalar_one_or_none()
        return patient is not None and await can_patient(
            db, user=user, action=READ_METADATA, patient=patient
        )
    return False


async def can_on_folder(db: AsyncSession, *, user: User, folder: Folder, action: str) -> bool:
    """Whether ``user`` may ``action`` on a folder.

    A folder of a record follows the record, whoever created it: created
    by a relative, it used to be out of the holder's reach. A folder of no
    patient belongs to the person who made it.
    """
    if user.is_admin:
        return True
    if folder.patient_id is None:
        return folder.owner_subject_id == user.subject_id
    patient = await db.get(Patient, folder.patient_id)
    if patient is None:
        return False
    return await can_patient(db, user=user, action=action, patient=patient)


async def get_folder_or_404(
    db: AsyncSession,
    *,
    folder_id: uuid.UUID,
    user: User,
    request: Request,
    action: str = READ_METADATA,
) -> Folder:
    """Load a folder ``user`` may ``action`` on; the folder counterpart of
    :func:`get_patient_or_404`. A caller who can open the folder but not do
    this gets a 403 that says so."""
    # Local: ``middleware`` imports ``auth``, which this module needs.
    from bvphoenix.middleware.problem_details import problem

    folder = await db.get(Folder, folder_id)
    if (
        folder is None
        or not within_assistant_reach(user, folder.patient_id)
        or not await can_on_folder(db, user=user, folder=folder, action=READ_METADATA)
    ):
        raise HTTPException(status_code=404, detail="folder not found")
    enforce_agent_patient_scope(request, folder.patient_id, scope="patients:read")
    if not await can_on_folder(db, user=user, folder=folder, action=action):
        raise problem(
            403,
            "access_level_too_low",
            "your access to this health record does not include this action",
            extra={"required": action},
        )
    return folder


# ---- Shares: who may change one after it exists ----


async def can_manage_grant(db: AsyncSession, *, user: User, grant: Grant) -> bool:
    """Whether ``user`` may edit, extend or send again ``grant``: whoever
    may share the thing it opens today. Having issued it is not enough,
    or somebody whose access was taken away could go on renewing it.
    """
    if user.is_admin:
        return True
    if grant.resource_kind == "patient":
        patient = await db.get(Patient, grant.resource_id)
        return patient is not None and await can_patient(
            db, user=user, action=SHARE, patient=patient
        )
    if grant.resource_kind == "study":
        study = await db.get(ImagingStudy, grant.resource_id)
        return study is not None and await can(db, user=user, action=SHARE, study=study)
    if grant.resource_kind == "folder":
        folder = await db.get(Folder, grant.resource_id)
        return folder is not None and await can_on_folder(
            db, user=user, folder=folder, action=SHARE
        )
    return False


async def can_revoke_grant(db: AsyncSession, *, user: User, grant: Grant) -> bool:
    """Whether ``user`` may stop ``grant``: whoever may share the thing it
    opens, and whoever issued it even after losing that power, since
    stopping a share only takes access away."""
    return grant.grantor_subject_id == user.subject_id or await can_manage_grant(
        db, user=user, grant=grant
    )


# ---- What an AI assistant reaches, for checks made by hand ----


def grants_within_assistant_reach(user: User | None) -> ColumnElement[bool] | None:
    """A condition on ``Grant`` keeping the grants (and so the share
    links) whose resource belongs to a patient of the assistant acting
    for ``user``; ``None`` for a person. A grant on a patient, a study
    of that patient or a folder of that patient is in reach; any other
    kind is not."""
    reach = assistant_patients(user)
    if reach is None:
        return None
    return or_(
        and_(Grant.resource_kind == "patient", Grant.resource_id.in_(reach)),
        and_(
            Grant.resource_kind == "study",
            Grant.resource_id.in_(
                select(ImagingStudy.id).where(ImagingStudy.patient_id.in_(reach))
            ),
        ),
        and_(
            Grant.resource_kind == "folder",
            Grant.resource_id.in_(select(Folder.id).where(Folder.patient_id.in_(reach))),
        ),
    )


async def grant_within_assistant_reach(db: AsyncSession, user: User | None, grant: Grant) -> bool:
    condition = grants_within_assistant_reach(user)
    if condition is None:
        return True
    hit = await db.execute(select(Grant.id).where(Grant.id == grant.id, condition))
    return hit.first() is not None


async def job_within_assistant_reach(db: AsyncSession, user: User | None, job: Job) -> bool:
    """Whether every resource a job was scoped to belongs to a patient
    of the assistant acting for ``user``; always true for a person.

    A job's ``scope_ids`` name patients, studies or documents depending
    on its kind. Anything else (a lesion track, the owner's account for
    a GDPR export) or no scope at all is out of reach.
    """
    reach = assistant_patients(user)
    if reach is None:
        return True
    ids = {uuid.UUID(str(i)) for i in (job.scope_ids or [])}
    if not ids:
        return False
    rest = ids - reach
    if not rest:
        return True
    studies = await db.execute(
        select(ImagingStudy.id, ImagingStudy.patient_id).where(ImagingStudy.id.in_(rest))
    )
    documents = await db.execute(
        select(Document.id, Document.patient_id).where(Document.id.in_(rest))
    )
    owned = dict([*studies.all(), *documents.all()])
    return all(rid in owned and owned[rid] in reach for rid in rest)
