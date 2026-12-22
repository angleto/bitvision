"""An AI assistant reaches only the routes ``auth.agent_routes`` opens to
it, with the scope each one names, and only its own patients.

Found by an independent verification of b86f318, with an assistant
holding ``patients:read`` on one patient of its owner: it enrolled a
second factor on its owner's account (``POST /api/mfa/setup`` answered
200 with the TOTP secret), passed the access check of
``GET /api/documents/{id}/download`` for a document of a patient never
shared with it, and created a folder and a public share link.

Observed failing on 2026-12-19 with the door's map check removed
(``POST /api/mfa/setup`` and ``GET /api/me/sessions`` answered 200), and
with the patient narrowing removed (``GET /api/patients`` listed the
unshared patient, and the download of its document passed the access
check, answering "no binary attachment" instead of "document not
found").
"""

from __future__ import annotations

import secrets
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import delete, select

from bvphoenix.auth import require_admin, require_person
from bvphoenix.auth.agent_routes import AGENT_ROUTE_ENTRIES, AGENT_ROUTES
from bvphoenix.auth.agent_scopes import SCOPE_CATALOG
from bvphoenix.auth.assistant_reach import assistant_patients, narrow_to_assistant_patients
from bvphoenix.auth.deps import (
    optional_user,
    public_user,
    require_user,
    require_user_or_enrolment,
)
from bvphoenix.db.models import (
    Document,
    Folder,
    FolderItem,
    Grant,
    Job,
    Patient,
    UploadSession,
    User,
)
from bvphoenix.db.models.folders import FOLDER_ITEM_KINDS
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID, ShareLink
from bvphoenix.main import app
from bvphoenix.services.download_tokens import (
    consume_download_token,
    issue_download_token,
)
from bvphoenix.services.folders import _PATIENT_OF_ITEM
from bvphoenix.services.permissions import job_within_assistant_reach
from tests.conftest import client_as, client_as_bearer, skip_if_no_db

_CREDENTIAL_DEPS = {require_user, optional_user, public_user, require_user_or_enrolment}
_PERSON_DEPS = {require_person, require_admin}


def _routes() -> dict[tuple[str, str], APIRoute]:
    return {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }


def _calls(route: APIRoute) -> set[object]:
    found: set[object] = set()
    stack = [route.dependant]
    while stack:
        dependant = stack.pop()
        for sub in dependant.dependencies:
            found.add(sub.call)
            stack.append(sub)
    return found


def test_every_entry_names_a_route_that_exists() -> None:
    stale = set(AGENT_ROUTES) - set(_routes())
    assert stale == set()


def test_no_route_is_declared_twice() -> None:
    counts = Counter((method, path) for method, path, _ in AGENT_ROUTE_ENTRIES)
    assert [key for key, n in counts.items() if n > 1] == []


def test_every_scope_is_one_an_assistant_can_be_granted() -> None:
    grantable = {s.id for s in SCOPE_CATALOG if not s.human_only}
    named = {scope for _, _, scopes in AGENT_ROUTE_ENTRIES for scope in scopes}
    assert named - grantable == set()


def test_every_entry_resolves_a_credential() -> None:
    """The door is reached through the credential: a route that takes
    none is anonymous, and an entry for it would say nothing."""
    routes = _routes()
    anonymous = [key for key in AGENT_ROUTES if not (_calls(routes[key]) & _CREDENTIAL_DEPS)]
    assert anonymous == []


def test_no_route_reserved_to_a_person_is_open_to_assistants() -> None:
    routes = _routes()
    reserved = [key for key in AGENT_ROUTES if _calls(routes[key]) & _PERSON_DEPS]
    assert reserved == []


async def _two_patients_and_an_assistant(db_session, make_user, agent_token, scopes):
    owner = await make_user()
    shared = Patient(display_name="Shared", managed_by_subject_id=owner.subject_id)
    other = Patient(display_name="Not shared", managed_by_subject_id=owner.subject_id)
    db_session.add_all([shared, other])
    await db_session.flush()
    raw, _, _, _ = await agent_token(owner=owner, scopes=scopes, patient_ids=[shared.id])
    return raw, shared, other


def _document(patient: Patient) -> Document:
    return Document(
        id=uuid.uuid4(),
        patient_id=patient.id,
        kind_id="unclassified",
        provenance_id="manual_entry",
        authority_id="original",
        title="referto.pdf",
        # No blob: past the access check the route answers "no binary
        # attachment", which tells an authorised read from a refused one
        # without object storage.
        file_s3_key=None,
        file_content_type="application/pdf",
    )


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_assistant_is_refused_what_belongs_to_its_owner(
    db_session, make_user, agent_token
):
    raw, _, _ = await _two_patients_and_an_assistant(
        db_session, make_user, agent_token, ["patients:read"]
    )
    async with client_as_bearer(db_session, raw) as agent:
        mfa = await agent.post("/api/mfa/setup")
        sessions = await agent.get("/api/me/sessions")
        folder = await agent.post("/api/folders", json={"name": "mine"})
        me = await agent.get("/api/me/scopes")
    assert [mfa.status_code, sessions.status_code] == [403, 403]
    assert mfa.json()["type"].endswith("/assistant_route_not_open")
    assert folder.status_code == 403
    assert folder.json()["required_scope"] == ["folders:write"]
    assert me.status_code == 200


@pytest.mark.asyncio
@skip_if_no_db
async def test_an_assistant_reaches_only_its_own_patients(db_session, make_user, agent_token):
    raw, shared, other = await _two_patients_and_an_assistant(
        db_session, make_user, agent_token, ["patients:read", "documents:download"]
    )
    folder = Folder(
        id=uuid.uuid4(),
        name="referti",
        owner_subject_id=other.managed_by_subject_id,
        patient_id=other.id,
    )
    doc = _document(other)
    db_session.add_all([folder, doc])
    await db_session.flush()
    db_session.add(FolderItem(folder_id=folder.id, resource_kind="document", resource_id=doc.id))
    await db_session.commit()
    async with client_as_bearer(db_session, raw) as agent:
        mine = await agent.get(f"/api/patients/{shared.id}")
        theirs = await agent.get(f"/api/patients/{other.id}")
        listed = await agent.get("/api/patients")
        download = await agent.get(f"/api/documents/{doc.id}/download")
    # Removed before asserting, the document before its folder (the
    # reverse is refused), so a failure leaves nothing behind.
    await db_session.execute(delete(Document).where(Document.id == doc.id))
    await db_session.execute(delete(Folder).where(Folder.id == folder.id))
    await db_session.commit()
    assert download.status_code == 404
    assert download.json()["detail"] == "document not found"
    assert mine.status_code == 200
    assert theirs.status_code in (403, 404)
    body = listed.json()
    rows = body["items"] if isinstance(body, dict) else body
    assert {row["id"] for row in rows} == {str(shared.id)}


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.data[key] = value

    async def getdel(self, key: str) -> str | None:
        return self.data.pop(key, None)


@pytest.mark.asyncio
async def test_a_download_token_carries_the_assistant_patients() -> None:
    """The token is consumed without the assistant's credential, so its
    reach must travel with it."""
    redis = _Redis()
    sid, rid, pid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token, _ = await issue_download_token(
        redis,
        subject_id=sid,
        resource_kind="document",
        resource_id=rid,
        assistant_patients=frozenset({pid}),
    )
    grant = await consume_download_token(redis, token, resource_kind="document", resource_id=rid)
    assert grant is not None
    assert grant.assistant_patients == frozenset({pid})

    person, _ = await issue_download_token(
        redis, subject_id=sid, resource_kind="document", resource_id=rid
    )
    grant = await consume_download_token(redis, person, resource_kind="document", resource_id=rid)
    assert grant is not None and grant.assistant_patients is None


def test_a_person_is_not_narrowed() -> None:
    class _User:
        pass

    assert assistant_patients(_User()) is None  # type: ignore[arg-type]  # duck-typed: only the attribute is read


@pytest.mark.asyncio
@skip_if_no_db
async def test_what_the_owner_made_for_another_patient_is_out_of_reach(
    db_session, make_user, agent_token
):
    """Routes that check ownership by hand rather than through
    ``services.permissions``. Found by the verification of 7b19ca9: the
    assistant listed and unlocked a share link of patient B (token,
    password removed), read B's export job, listed B's folder and a
    folder with no patient."""
    owner = await make_user()
    shared = Patient(display_name="Shared", managed_by_subject_id=owner.subject_id)
    other = Patient(display_name="Not shared", managed_by_subject_id=owner.subject_id)
    db_session.add_all([shared, other])
    await db_session.flush()
    theirs = Folder(
        id=uuid.uuid4(), name="theirs", owner_subject_id=owner.subject_id, patient_id=other.id
    )
    personal = Folder(id=uuid.uuid4(), name="personal", owner_subject_id=owner.subject_id)
    grant = Grant(
        id=uuid.uuid4(),
        resource_kind="patient",
        resource_id=other.id,
        grantor_subject_id=owner.subject_id,
        grantee_subject_id=PUBLIC_SUBJECT_ID,
        permissions=["read:metadata"],
        valid_until=datetime.now(UTC) + timedelta(hours=1),
    )
    job = Job(
        id=uuid.uuid4(),
        kind="patient_export",
        owner_subject_id=owner.subject_id,
        idempotency_key=f"reach-{uuid.uuid4()}",
        status="succeeded",
        input={},
        expires_at=datetime.now(UTC) + timedelta(days=1),
        scope_ids=[other.id],
    )
    upload = UploadSession(
        id=uuid.uuid4(),
        owner_subject_id=owner.subject_id,
        patient_id=other.id,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    db_session.add_all([theirs, personal, grant, job, upload])
    await db_session.flush()
    link = ShareLink(
        id=uuid.uuid4(), grant_id=grant.id, token=secrets.token_urlsafe(24), password_hash="x" * 60
    )
    db_session.add(link)
    await db_session.commit()
    scopes = ["patients:read", "sharing:write", "folders:read", "folders:write"]
    scopes += ["fascicolo:export", "documents:ingest", "health_record:export", "consent:read"]
    raw, _, _, _ = await agent_token(owner=owner, scopes=scopes, patient_ids=[shared.id])

    async with client_as_bearer(db_session, raw) as agent:
        links = await agent.get("/api/share-links")
        unlock = await agent.patch(f"/api/share-links/{link.id}", json={"password": ""})
        revoke = await agent.delete(f"/api/share-links/{link.id}")
        read_job = await agent.get(f"/api/jobs/{job.id}")
        folders = await agent.get("/api/folders")
        personal_folder = await agent.get(f"/api/folders/{personal.id}")
        new_personal = await agent.post("/api/folders", json={"name": "loose"})
        session = await agent.get(f"/api/upload/sessions/{upload.id}")
        gdpr = await agent.post("/api/gdpr/export")

    await db_session.refresh(link)
    assert link.password_hash == "x" * 60
    assert links.status_code == 200
    assert str(link.id) not in links.text
    assert [unlock.status_code, revoke.status_code] == [404, 404]
    assert read_job.status_code == 404
    listed = {row["id"] for row in folders.json()}
    assert {str(theirs.id), str(personal.id)} & listed == set()
    assert [personal_folder.status_code, new_personal.status_code] == [404, 404]
    assert session.status_code == 404
    assert gdpr.json()["type"].endswith("/assistant_route_not_open")

    await db_session.execute(delete(ShareLink).where(ShareLink.id == link.id))
    await db_session.execute(delete(Grant).where(Grant.id == grant.id))
    await db_session.execute(delete(Job).where(Job.id == job.id))
    await db_session.execute(delete(UploadSession).where(UploadSession.id == upload.id))
    await db_session.execute(delete(Folder).where(Folder.id.in_([theirs.id, personal.id])))
    await db_session.commit()


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_download_token_for_a_job_is_narrowed_too(db_session, make_user):
    """The verification of 7b19ca9 consumed a job_result token of patient
    B anonymously and passed the ownership gate."""
    owner = await make_user()
    other = Patient(display_name="Not shared", managed_by_subject_id=owner.subject_id)
    db_session.add(other)
    await db_session.flush()
    job = Job(
        id=uuid.uuid4(),
        kind="patient_export",
        owner_subject_id=owner.subject_id,
        idempotency_key=f"reach-{uuid.uuid4()}",
        status="succeeded",
        input={},
        expires_at=datetime.now(UTC) + timedelta(days=1),
        scope_ids=[other.id],
    )
    db_session.add(job)
    await db_session.commit()
    narrowed = User(subject_id=owner.subject_id, email="a@example.com")
    narrow_to_assistant_patients(narrowed, {uuid.uuid4()})
    assert not await job_within_assistant_reach(db_session, narrowed, job)
    person = User(subject_id=owner.subject_id, email="p@example.com")
    assert await job_within_assistant_reach(db_session, person, job)
    await db_session.execute(delete(Job).where(Job.id == job.id))
    await db_session.commit()


def test_every_folder_item_kind_resolves_to_a_patient() -> None:
    assert set(_PATIENT_OF_ITEM) == set(FOLDER_ITEM_KINDS)


@pytest.mark.asyncio
@skip_if_no_db
async def test_a_folder_takes_only_items_of_its_patient_the_caller_can_read(
    db_session, make_user, make_study, agent_token
):
    """Found by the verification of ade3cfd: an assistant granted patient
    A filed a study of patient B into a folder of A (201), and a share
    link on that folder made the study public. Observed failing with the
    check in ``add_item_to_folder`` removed: the foreign study was filed
    (201)."""
    owner = await make_user()
    shared = Patient(display_name="Shared", managed_by_subject_id=owner.subject_id)
    other = Patient(display_name="Not shared", managed_by_subject_id=owner.subject_id)
    db_session.add_all([shared, other])
    await db_session.flush()
    study_b, _ = await make_study(owner, patient=other)
    study_a, _ = await make_study(owner, patient=shared)
    folder_a = Folder(
        id=uuid.uuid4(), name="a", owner_subject_id=owner.subject_id, patient_id=shared.id
    )
    db_session.add(folder_a)
    await db_session.commit()
    raw, _, _, _ = await agent_token(
        owner=owner,
        scopes=["patients:read", "folders:write", "folders:read"],
        patient_ids=[shared.id],
    )
    stranger = await make_user()
    stranger_folder = Folder(id=uuid.uuid4(), name="mine", owner_subject_id=stranger.subject_id)
    db_session.add(stranger_folder)
    await db_session.commit()

    item = "/api/folders/{}/items"
    # People first: the test shares one DB session across requests, and the
    # door pins the assistant's patients on the owner's row in it. In
    # production each request has a session of its own.
    async with client_as(db_session, owner) as person:
        wrong_patient = await person.post(
            item.format(folder_a.id),
            json={"resource_kind": "study", "resource_id": str(study_b.id)},
        )
    async with client_as(db_session, stranger) as outsider:
        unreadable = await outsider.post(
            item.format(stranger_folder.id),
            json={"resource_kind": "study", "resource_id": str(study_a.id)},
        )

    async with client_as_bearer(db_session, raw) as agent:
        foreign = await agent.post(
            item.format(folder_a.id),
            json={"resource_kind": "study", "resource_id": str(study_b.id)},
        )
        own = await agent.post(
            item.format(folder_a.id),
            json={"resource_kind": "study", "resource_id": str(study_a.id)},
        )
    filed = set(
        (
            await db_session.execute(
                select(FolderItem.resource_id).where(
                    FolderItem.folder_id.in_([folder_a.id, stranger_folder.id])
                )
            )
        ).scalars()
    )
    await db_session.execute(
        delete(FolderItem).where(FolderItem.folder_id.in_([folder_a.id, stranger_folder.id]))
    )
    await db_session.execute(delete(Folder).where(Folder.id.in_([folder_a.id, stranger_folder.id])))
    await db_session.commit()
    assert foreign.status_code == 404
    assert own.status_code == 201
    assert wrong_patient.status_code == 422
    assert unreadable.status_code == 404
    assert filed == {study_a.id}
