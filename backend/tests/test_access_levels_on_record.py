"""What each access level can do on a health record, through the API.

The web app tells the person giving access that a manager has "full
control, sharing and deletion included" and that an editor "can also add
documents and notes". Measured on 81efef7, where the routes compared the
caller with the record's owner by hand, viewer/editor/manager got: open
the record 200/200/200, add a note, a folder or a contact, edit the
profile, create a share or see who has access 403/403/403. A manager
could do nothing an editor could not.

The same version let a viewer, and a guest who had come in from a link,
rename studies and create folders: those routes asked for
``read:metadata`` only.

Run against 81efef7, 11 of the 13 tests here fail: the matrix at every
level (a viewer renames a study and creates a folder; a manager gets 403
or 404 on everything it is promised), the viewer link doing the same, the
holder seeing no folder a relative had made, and the holder unable to
stop a manager's share.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from pydicom.uid import generate_uid
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.tokens import issue_access_token
from bvphoenix.db.models import (
    DataErasureRequest,
    Folder,
    Grant,
    ImagingStudy,
    Patient,
    PatientContact,
    Subject,
    User,
)
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID
from bvphoenix.services.access_levels import level_to_permissions
from bvphoenix.services.dicom_ingest import DicomIngestor
from bvphoenix.services.erasure import execute_erasure
from bvphoenix.services.permissions import (
    DELETE,
    ERASE_RECORD,
    NOT_FROM_A_LINK,
    SHARE,
    TRANSFER_OWNERSHIP,
)

from .conftest import client_as, client_as_bearer, skip_if_no_db
from .test_dicom_ingest_clinical_event import _build_dicom_blob, _RecordingStorage

pytestmark = [pytest.mark.asyncio, skip_if_no_db]


class Record:
    """A record managed by ``owner``, with people and grants on demand."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.people: list[uuid.UUID] = []

    async def person(self) -> User:
        sid = uuid.uuid4()
        self.db.add(Subject(id=sid, kind="user", display_name=f"levels-{sid.hex[:6]}"))
        await self.db.flush()
        user = User(
            subject_id=sid,
            email=f"levels-{sid.hex[:12]}@example.com",
            email_verified_at=datetime.now(UTC),
        )
        self.db.add(user)
        await self.db.commit()
        self.people.append(sid)
        return user

    async def open(self) -> Record:
        self.owner = await self.person()
        self.owner_id = self.owner.subject_id
        patient = Patient(display_name="Levels", managed_by_subject_id=self.owner_id)
        self.db.add(patient)
        await self.db.commit()
        self.id = patient.id
        return self

    async def grant(self, subject_id: uuid.UUID, level: str) -> uuid.UUID:
        grant = Grant(
            resource_kind="patient",
            resource_id=self.id,
            grantor_subject_id=self.owner_id,
            grantee_subject_id=subject_id,
            permissions=level_to_permissions(level),
        )
        self.db.add(grant)
        await self.db.commit()
        return grant.id

    async def member(self, level: str) -> User:
        user = await self.person()
        await self.grant(user.subject_id, level)
        return user

    async def withdraw(self, subject_id: uuid.UUID) -> None:
        await self.db.execute(
            text("UPDATE grants SET revoked_at = now() WHERE grantee_subject_id = :s"),
            {"s": subject_id},
        )
        await self.db.commit()

    async def study(self, owner_id: uuid.UUID, *, filed: bool = True) -> uuid.UUID:
        study = ImagingStudy(
            study_instance_uid=f"1.2.{uuid.uuid4().int}",
            owner_subject_id=owner_id,
            patient_id=self.id if filed else None,
            study_description="Before",
        )
        self.db.add(study)
        await self.db.commit()
        return study.id

    async def contact(self) -> uuid.UUID:
        contact = PatientContact(patient_id=self.id, label="Someone")
        self.db.add(contact)
        await self.db.commit()
        return contact.id

    async def folder(self, owner_id: uuid.UUID) -> uuid.UUID:
        folder = Folder(name="Reports", owner_subject_id=owner_id, patient_id=self.id)
        self.db.add(folder)
        await self.db.commit()
        return folder.id

    async def close(self) -> None:
        await self.db.rollback()
        p = {"p": self.id}
        for stmt in (
            "DELETE FROM share_links WHERE grant_id IN (SELECT id FROM grants WHERE resource_id = :p"
            " OR resource_id IN (SELECT id FROM imaging_studies WHERE patient_id = :p))",
            "DELETE FROM grants WHERE resource_id = :p"
            " OR resource_id IN (SELECT id FROM imaging_studies WHERE patient_id = :p)",
            "DELETE FROM calendar_subscriptions WHERE patient_id = :p",
            "DELETE FROM patient_contacts WHERE patient_id = :p",
            "DELETE FROM folders WHERE patient_id = :p",
            "DELETE FROM imaging_studies WHERE patient_id = :p",
            "DELETE FROM clinical_notes WHERE patient_id = :p",
            "DELETE FROM patients WHERE id = :p",
        ):
            await self.db.execute(text(stmt), p)
        await self.db.commit()


@pytest_asyncio.fixture
async def record(db_session: AsyncSession):
    rec = await Record(db_session).open()
    yield rec
    await rec.close()


async def _attempts(client, rec: Record, study_id: uuid.UUID, folder_id: uuid.UUID) -> dict:
    """One request per action, ordered so that none removes what the next needs."""
    base = f"/api/patients/{rec.id}"
    contact_id = await rec.contact()
    share = {"access_level": "viewer", "target": {"kind": "link_public"}, "mode": "claim"}
    calls = {
        "open": client.get(base),
        "note": client.post(
            f"{base}/notes",
            json={"target_kind": "patient", "target_id": str(rec.id), "body": "a note"},
        ),
        "profile": client.patch(base, json={"allergies": "none known"}, headers={"If-Match": "*"}),
        "new_folder": client.post("/api/folders", json={"name": "New", "patient_id": str(rec.id)}),
        "tree_folder": client.post(f"{base}/tree/folder", json={"name": "New too"}),
        "rename": client.post(
            f"{base}/tree/rename",
            json={"item_kind": "study", "item_id": str(study_id), "name": "After"},
        ),
        "contact": client.post(f"{base}/contacts", json={"label": "Added"}),
        "contact_channel": client.post(
            f"{base}/contacts/{contact_id}/configure-channel",
            json={"webhook_url": "https://notices.test/hook"},
        ),
        "calendar_address": client.post(
            f"{base}/calendar/subscriptions",
            json={},
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        "share": client.post(f"{base}/share", json=share),
        "share_study": client.post(f"/api/studies/{study_id}/share", json=share),
        "who_has_access": client.get(f"{base}/shares"),
        "delete_folder": client.delete(f"{base}/tree/folder/{folder_id}"),
        "unpublish_study": client.post(f"/api/studies/{study_id}/unpublish"),
        "erase_record": client.delete(base),
    }
    return {name: (await call).status_code for name, call in calls.items()}


READS = {"open"}
WRITES = {"note", "profile", "new_folder", "tree_folder", "rename"}
MANAGES = {
    "contact",
    "contact_channel",
    "calendar_address",
    "share",
    "share_study",
    "who_has_access",
    "delete_folder",
}
HOLDS = {"unpublish_study", "erase_record"}

ALLOWED = {
    "viewer": READS,
    "editor": READS | WRITES,
    "manager": READS | WRITES | MANAGES,
    "holder": READS | WRITES | MANAGES | HOLDS,
}


@pytest.mark.parametrize("level", list(ALLOWED))
async def test_a_level_does_what_it_says_and_nothing_else(
    db_session: AsyncSession, record: Record, level: str
) -> None:
    user = record.owner if level == "holder" else await record.member(level)
    study_id = await record.study(record.owner_id)
    folder_id = await record.folder(record.owner_id)

    async with client_as(db_session, user) as client:
        codes = await _attempts(client, record, study_id, folder_id)

    done = {name for name, code in codes.items() if code < 300}
    assert done == ALLOWED[level], codes
    assert {c for n, c in codes.items() if n not in done} <= {403}, codes


@pytest.mark.parametrize("level", ["viewer", "manager"])
async def test_a_link_never_shares_deletes_or_writes_in_the_record(
    db_session: AsyncSession, record: Record, level: str
) -> None:
    """A link can be forwarded, so its holder is not known: the level applies
    in full only once attached to an account."""
    grant_id = await record.grant(PUBLIC_SUBJECT_ID, level)
    study_id = await record.study(record.owner_id)
    folder_id = await record.folder(record.owner_id)
    token = issue_access_token(
        subject_id=PUBLIC_SUBJECT_ID, email="shared-link", is_admin=False, grant_id=grant_id
    )
    async with client_as_bearer(db_session, token) as client:
        codes = await _attempts(client, record, study_id, folder_id)

    done = {name for name, code in codes.items() if code < 300}
    assert done == READS, codes


async def test_the_screen_is_told_what_the_server_will_accept(
    db_session: AsyncSession, record: Record
) -> None:
    for level in ("viewer", "editor", "manager"):
        async with client_as(db_session, await record.member(level)) as client:
            told = (await client.get(f"/api/patients/{record.id}")).json()["my_permissions"]
        assert set(told) == set(level_to_permissions(level)), level
    async with client_as(db_session, record.owner) as client:
        told = (await client.get(f"/api/patients/{record.id}")).json()["my_permissions"]
    assert {ERASE_RECORD, TRANSFER_OWNERSHIP, DELETE, SHARE} <= set(told)

    grant_id = await record.grant(PUBLIC_SUBJECT_ID, "manager")
    token = issue_access_token(
        subject_id=PUBLIC_SUBJECT_ID, email="shared-link", is_admin=False, grant_id=grant_id
    )
    async with client_as_bearer(db_session, token) as client:
        told = (await client.get(f"/api/patients/{record.id}")).json()["my_permissions"]
    assert not set(told) & NOT_FROM_A_LINK


async def test_the_holder_controls_what_a_relative_brought_in(
    db_session: AsyncSession, record: Record
) -> None:
    """Studies and folders belong to the record, not to whoever added them."""
    relative = await record.member("editor")
    study_id = await record.study(relative.subject_id)
    folder_id = await record.folder(relative.subject_id)
    share = {"access_level": "viewer", "target": {"kind": "link_public"}, "mode": "claim"}

    async with client_as(db_session, record.owner) as client:
        folders = await client.get("/api/folders", params={"patient_id": str(record.id)})
        crumbs = await client.get(
            f"/api/patients/{record.id}/tree/breadcrumb",
            params={"item_id": str(folder_id), "item_kind": "folder"},
        )
        listed = await client.get("/api/studies", params={"patient_id": str(record.id)})
        shared = await client.post(f"/api/studies/{study_id}/share", json=share)
        renamed = await client.patch(f"/api/folders/{folder_id}", json={"name": "Renamed"})

    assert str(folder_id) in [f["id"] for f in folders.json()], folders.text
    assert [c["name"] for c in crumbs.json()][1:] == ["Reports"], crumbs.text
    assert str(study_id) in listed.text
    assert (shared.status_code, renamed.status_code) == (201, 200), (shared.text, renamed.text)


async def test_the_holder_stops_a_share_a_manager_made(
    db_session: AsyncSession, record: Record
) -> None:
    manager = await record.member("manager")
    viewer = await record.member("viewer")
    share = {"access_level": "viewer", "target": {"kind": "link_public"}, "mode": "claim"}
    async with client_as(db_session, manager) as client:
        made = await client.post(f"/api/patients/{record.id}/share", json=share)
    link = f"/api/share-links/{made.json()['id']}"

    async with client_as(db_session, viewer) as client:
        assert (await client.delete(link)).status_code == 403
    async with client_as(db_session, record.owner) as client:
        assert (await client.delete(link)).status_code == 204


async def test_an_uploaded_study_follows_its_record(
    db_session: AsyncSession, record: Record
) -> None:
    """Uploading a study gives no say of its own once it is in a record.

    With the former check (the uploader compared by id) sharing answered
    201 and unpublishing 200 for a collaborator.
    """
    relative = await record.member("editor")
    study_id = await record.study(relative.subject_id)
    loose_id = await record.study(relative.subject_id, filed=False)
    share = {"access_level": "viewer", "target": {"kind": "link_public"}, "mode": "claim"}

    async def codes() -> dict[str, int]:
        async with client_as(db_session, relative) as client:
            listed = (await client.get("/api/studies")).json()["items"]
            return {
                "open": (await client.get(f"/api/studies/{study_id}")).status_code,
                "share": (
                    await client.post(f"/api/studies/{study_id}/share", json=share)
                ).status_code,
                "unpublish": (await client.post(f"/api/studies/{study_id}/unpublish")).status_code,
                "listed": int(str(study_id) in {i["id"] for i in listed}),
                "loose": (await client.get(f"/api/studies/{loose_id}")).status_code,
                "loose_share": (
                    await client.post(f"/api/studies/{loose_id}/share", json=share)
                ).status_code,
            }

    mine = {"loose": 200, "loose_share": 201}
    assert await codes() == {"open": 200, "share": 403, "unpublish": 403, "listed": 1} | mine
    await record.withdraw(relative.subject_id)
    assert await codes() == {"open": 404, "share": 404, "unpublish": 404, "listed": 0} | mine


async def test_a_private_study_is_not_published_and_the_answer_says_why(
    db_session: AsyncSession, record: Record
) -> None:
    """Only a study given to the public catalogue can be public.

    On 7ec0793 the database constraint was the only refusal and reached the
    caller as an unhandled ``IntegrityError``.
    """
    study_id = await record.study(record.owner_id)
    async with client_as(db_session, record.owner) as client:
        answer = await client.post(f"/api/studies/{study_id}/publish")
    assert answer.status_code == 409
    assert answer.json()["type"].endswith("/study_not_publishable")


async def test_a_share_is_not_renewed_by_somebody_who_lost_access(
    db_session: AsyncSession, record: Record
) -> None:
    """While having issued it was enough, extending answered 200."""
    manager = await record.member("manager")
    share = {"access_level": "viewer", "target": {"kind": "link_public"}, "mode": "claim"}
    async with client_as(db_session, manager) as client:
        made = await client.post(f"/api/patients/{record.id}/share", json=share)
    link = f"/api/share-links/{made.json()['id']}"
    await record.withdraw(manager.subject_id)

    async with client_as(db_session, manager) as client:
        extend = await client.post(f"{link}/extend", json={"add_months": 1})
        assert extend.status_code == 403, extend.text
        assert (await client.delete(link)).status_code == 204


async def test_uploading_again_does_not_carry_a_study_out_of_its_record(
    db_session: AsyncSession, record: Record
) -> None:
    """Without the check in the ingestor the study was handed back for the
    other record, and the upload then refiled it there."""
    relative = await record.member("editor")
    study_id = await record.study(relative.subject_id)
    study = await db_session.get(ImagingStudy, study_id)
    uploader = await db_session.get(Subject, relative.subject_id)
    blob = _build_dicom_blob(
        study_uid=study.study_instance_uid, series_uid=generate_uid(), sop_uid=generate_uid()
    )

    async def upload(into: uuid.UUID | None):
        ingestor = DicomIngestor(
            db=db_session,
            storage=_RecordingStorage(),  # type: ignore[arg-type]
            bucket="raw",
            owner=uploader,
            into_patient_id=into,
        )
        return await ingestor.bulk_ingest_blobs([blob]), ingestor.touched_studies

    stats, touched = await upload(uuid.uuid4())
    assert not touched
    assert [(e.code, e.message) for e in stats.errors] == [
        ("in_another_record", "this study is already in another health record")
    ]
    stats, touched = await upload(record.id)
    assert not stats.errors
    assert [s.id for s in touched.values()] == [study_id]

    assert (await upload(None))[1]
    await record.withdraw(relative.subject_id)
    assert not (await upload(None))[1]


async def test_a_study_outlives_the_account_that_uploaded_it(
    db_session: AsyncSession, record: Record
) -> None:
    """Without a holder to pass it to, the study was deleted."""
    relative = await record.member("editor")
    study_id = await record.study(relative.subject_id)
    request = DataErasureRequest(
        user_subject_id=relative.subject_id, scope="studies", status="pending"
    )
    db_session.add(request)
    await db_session.flush()

    await execute_erasure(db_session, request=request)

    study = await db_session.get(ImagingStudy, study_id, populate_existing=True)
    assert study is not None
    assert study.owner_subject_id == record.owner_id


async def test_a_stranger_is_told_the_record_does_not_exist(
    db_session: AsyncSession, record: Record
) -> None:
    stranger = await record.person()
    study_id = await record.study(record.owner_id)
    folder_id = await record.folder(record.owner_id)
    async with client_as(db_session, stranger) as client:
        codes = await _attempts(client, record, study_id, folder_id)
    assert set(codes.values()) == {404}, codes


async def test_an_editor_cannot_change_who_has_access_through_the_profile(
    db_session: AsyncSession, record: Record
) -> None:
    editor = await record.member("editor")
    async with client_as(db_session, editor) as client:
        r = await client.patch(
            f"/api/patients/{record.id}", json={"allergies": "x", "contacts": [{"label": "Mine"}]}
        )
    assert r.status_code == 403, r.text


# ---- The patient as a holder of a record somebody else manages ----


async def _contact_with_access(rec: Record, user: User, level: str = "editor") -> uuid.UUID:
    grant_id = await rec.grant(user.subject_id, level)
    contact = PatientContact(
        patient_id=rec.id,
        label="The patient",
        delegation_subject_id=user.subject_id,
        delegation_grant_id=grant_id,
        delegation_level=level,
    )
    rec.db.add(contact)
    await rec.db.commit()
    return contact.id


async def test_naming_the_patient_makes_them_a_holder_and_can_be_undone(
    db_session: AsyncSession, record: Record
) -> None:
    patient_user = await record.person()
    contact_id = await _contact_with_access(record, patient_user)
    who = f"/api/patients/{record.id}/shares"
    name = f"/api/patients/{record.id}/contacts/{contact_id}/holder"

    async with client_as(db_session, patient_user) as client:
        assert (await client.get(who)).status_code == 403
        # Not something to award oneself.
        assert (await client.put(name)).status_code == 403
    async with client_as(db_session, record.owner) as client:
        assert (await client.put(name)).status_code == 204
        assert (await client.put(name)).status_code == 204
        assert (await client.get(who)).status_code == 200  # whoever manages it stays
    async with client_as(db_session, patient_user) as client:
        assert (await client.get(who)).status_code == 200
        mine = (await client.get(f"/api/patients/{record.id}")).json()
        assert mine["origin"] == "mine"
        assert "erase:record" in mine["my_permissions"]
    async with client_as(db_session, record.owner) as client:
        assert (await client.delete(f"/api/patients/{record.id}/holder")).status_code == 204
    async with client_as(db_session, patient_user) as client:
        assert (await client.get(who)).status_code == 403


async def test_a_manager_cannot_name_a_holder(db_session: AsyncSession, record: Record) -> None:
    manager = await record.member("manager")
    contact_id = await _contact_with_access(record, await record.person())
    async with client_as(db_session, manager) as client:
        r = await client.put(f"/api/patients/{record.id}/contacts/{contact_id}/holder")
    assert r.status_code == 403, r.text


async def test_only_a_contact_who_opens_the_record_can_be_the_patient(
    db_session: AsyncSession, record: Record
) -> None:
    user = await record.person()
    contact_id = await _contact_with_access(record, user)
    await db_session.execute(
        text("UPDATE grants SET revoked_at = now() WHERE grantee_subject_id = :s"),
        {"s": user.subject_id},
    )
    await db_session.commit()
    async with client_as(db_session, record.owner) as client:
        r = await client.put(f"/api/patients/{record.id}/contacts/{contact_id}/holder")
    assert r.status_code == 409, r.text
    assert "contact_has_no_account" in r.text
