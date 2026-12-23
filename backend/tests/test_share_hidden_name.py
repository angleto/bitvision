"""A share made with the patient's name hidden hides it wherever images leave.

The grantor ticks "hide the patient's name" once. These tests follow that
choice from the share route to the bytes, for each way a recipient signs in.

Observed on 81efef7, each for its own reason: the share route stored
``deidentify = false`` whatever was asked; the download read the grant from the
``Authorization`` header only, so both an account and a cookie session got the
name; the export never looked at the grant; the archive prepared for a folder
link was built as its owner sees it; a share addressed to an unverified account
was handed to that account; and an account holding a folder share could not open
the studies inside it. The revocation half of the last test was observed failing
with only the folder's own grant revoked.
"""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime

import pydicom
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from bvphoenix.auth.tokens import issue_access_token
from bvphoenix.db.models import Folder, FolderItem, Grant, Patient, ShareLink
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID
from bvphoenix.db.session import get_db
from bvphoenix.main import app
from bvphoenix.services.invitations import transfer_link_to_account
from bvphoenix.services.jobs import JobCapExceededError
from bvphoenix.services.patient_export import _build_export_plan
from bvphoenix.services.permissions import ALL_PERMS, READ_METADATA, can
from tests.conftest import client_as, skip_if_no_db
from tests.test_dicomweb import _add_instance, _dicom_bytes, _FakeStorage

pytestmark = skip_if_no_db

NAME = "Test^Patient"


@pytest_asyncio.fixture
async def record(db_session, make_user, make_study, monkeypatch):
    """An owner, their patient, one CT instance carrying the patient's name."""
    owner = await make_user()
    patient = Patient(
        id=uuid.uuid4(), managed_by_subject_id=owner.subject_id, display_name="Shared patient"
    )
    db_session.add(patient)
    await db_session.flush()
    study, series = await make_study(owner, patient=patient)
    sop = f"1.2.{uuid.uuid4().int}"[:48]
    key = f"raw/{sop}"
    inst = await _add_instance(db_session, series, sop, key=key)
    await db_session.commit()
    storage = _FakeStorage({key: _dicom_bytes("1.2.3", "1.2.4", sop)})
    monkeypatch.setattr("bvphoenix.api.studies.core.get_s3_storage", lambda: storage)
    patient_id = patient.id
    yield owner, patient, study, inst
    await db_session.rollback()
    for stmt in (
        "DELETE FROM share_links WHERE grant_id IN (SELECT id FROM grants WHERE resource_id = :p)",
        "DELETE FROM grants WHERE resource_id = :p",
        "DELETE FROM grants WHERE resource_id IN "
        "(SELECT id FROM imaging_studies WHERE patient_id = :p)",
        "DELETE FROM clinical_events WHERE patient_id = :p",
        "DELETE FROM patients WHERE id = :p",
    ):
        await db_session.execute(text(stmt), {"p": patient_id})
    await db_session.commit()


async def _recipient(db_session, make_user, *, verified: bool = True):
    user = await make_user(email=f"doctor-{uuid.uuid4().hex[:8]}@test.local")
    user.email_verified_at = datetime.now(UTC) if verified else None
    await db_session.commit()
    return user


async def _share(db_session, owner, patient, recipient, **extra) -> Grant:
    async with client_as(db_session, owner) as client:
        r = await client.post(
            f"/api/patients/{patient.id}/share",
            json={
                "access_level": "viewer",
                "download": True,
                "target": {"kind": "link_public"},
                "recipient_email": recipient.email,
                "mode": "claim",
                **extra,
            },
        )
    assert r.status_code == 201, r.text
    return (
        await db_session.execute(select(Grant).where(Grant.resource_id == patient.id))
    ).scalar_one()


async def _name_served_to(db_session, user, inst) -> str:
    async with client_as(db_session, user) as client:
        r = await client.get(f"/api/instances/{inst.id}/file")
    assert r.status_code == 200, r.text
    return str(pydicom.dcmread(io.BytesIO(r.content)).get("PatientName", ""))


@pytest.mark.parametrize("asked", [{}, {"deidentify": True}])
async def test_an_account_receives_the_images_without_the_name(
    db_session, make_user, record, asked
):
    owner, patient, _study, inst = record
    doctor = await _recipient(db_session, make_user)
    grant = await _share(db_session, owner, patient, doctor, **asked)
    assert grant.grantee_subject_id == doctor.subject_id
    assert grant.deidentify is True
    assert await _name_served_to(db_session, doctor, inst) != NAME
    # The owner's own copy is untouched.
    assert await _name_served_to(db_session, owner, inst) == NAME


async def test_the_name_is_served_when_the_grantor_shows_it(db_session, make_user, record):
    owner, patient, _study, inst = record
    doctor = await _recipient(db_session, make_user)
    await _share(db_session, owner, patient, doctor, deidentify=False)
    assert await _name_served_to(db_session, doctor, inst) == NAME


async def test_a_relative_who_sees_the_name_keeps_seeing_it(db_session, make_user, record):
    owner, patient, _study, inst = record
    relative = await _recipient(db_session, make_user)
    await _share(db_session, owner, patient, relative)
    db_session.add(
        Grant(
            resource_kind="patient",
            resource_id=patient.id,
            grantor_subject_id=owner.subject_id,
            grantee_subject_id=relative.subject_id,
            permissions=sorted(ALL_PERMS),
            conditions={"scope": "delegation"},
            deidentify=False,
            purpose="family delegation",
        )
    )
    await db_session.commit()
    assert await _name_served_to(db_session, relative, inst) == NAME


@pytest.mark.parametrize("via", ["cookie", "header"])
async def test_a_link_session_hides_the_name_however_it_is_carried(db_session, record, via):
    owner, patient, _study, inst = record
    grant = Grant(
        resource_kind="patient",
        resource_id=patient.id,
        grantor_subject_id=owner.subject_id,
        grantee_subject_id=PUBLIC_SUBJECT_ID,
        permissions=["read:metadata", "read:pixels", "download:dicom"],
        conditions={"scope": "link_public"},
        deidentify=True,
        purpose="link",
    )
    db_session.add(grant)
    await db_session.commit()
    token = issue_access_token(
        subject_id=PUBLIC_SUBJECT_ID, email="", is_admin=False, grant_id=grant.id
    )
    carried = (
        {"cookies": {"bvp_session": token}}
        if via == "cookie"
        else {"headers": {"Authorization": f"Bearer {token}"}}
    )

    async def _db():
        yield db_session

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", **carried
        ) as client:
            r = await client.get(f"/api/instances/{inst.id}/file")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
    assert r.status_code == 200, r.text
    assert str(pydicom.dcmread(io.BytesIO(r.content)).get("PatientName", "")) != NAME


async def test_an_export_hides_the_name_for_the_same_reader(db_session, make_user, record):
    owner, patient, _study, _inst = record
    doctor = await _recipient(db_session, make_user)
    await _share(db_session, owner, patient, doctor)

    async def _hidden(user) -> list[bool]:
        _manifest, work = await _build_export_plan(db_session, user, patient, {"dicom"})
        return [w["deidentify"] for w in work if w["kind"] == "blob"]

    assert await _hidden(doctor) == [True]
    assert await _hidden(owner) == [False]


async def test_a_share_is_not_handed_to_an_unverified_account(db_session, make_user, record):
    """Anyone can register somebody else's address; only the link reaches
    the mailbox."""
    owner, patient, _study, _inst = record
    squatter = await _recipient(db_session, make_user, verified=False)
    grant = await _share(db_session, owner, patient, squatter)
    assert grant.grantee_subject_id == PUBLIC_SUBJECT_ID


@pytest_asyncio.fixture
async def folder(db_session, record):
    owner, patient, study, _inst = record
    folder = Folder(
        id=uuid.uuid4(), name="Shared", owner_subject_id=owner.subject_id, patient_id=patient.id
    )
    db_session.add(folder)
    await db_session.flush()
    db_session.add(FolderItem(folder_id=folder.id, resource_kind="study", resource_id=study.id))
    await db_session.commit()
    folder_id = folder.id
    yield folder
    await db_session.rollback()
    for stmt in (
        "DELETE FROM grants WHERE resource_id = :f",
        "DELETE FROM folder_items WHERE folder_id = :f",
        "DELETE FROM folders WHERE id = :f",
    ):
        await db_session.execute(text(stmt), {"f": folder_id})
    await db_session.commit()


async def _share_folder(db_session, owner, folder, monkeypatch) -> tuple[str, list[dict]]:
    """Share the folder by link; returns the link id and the archives queued."""
    queued: list[dict] = []

    async def _enqueue(_db, **kwargs):
        queued.append(kwargs["canonical_input"])
        raise JobCapExceededError(scope="user", used=0, cap=0)

    monkeypatch.setattr("bvphoenix.services.jobs.enqueue_or_get", _enqueue)
    async with client_as(db_session, owner) as client:
        r = await client.post(
            f"/api/folders/{folder.id}/share-link",
            json={"access_level": "viewer", "download": True, "target": {"kind": "link_public"}},
        )
    assert r.status_code == 201, r.text
    return r.json()["id"], queued


async def test_the_archive_prepared_for_a_folder_link_hides_the_name(
    db_session, record, folder, monkeypatch
):
    owner = record[0]
    _link, queued = await _share_folder(db_session, owner, folder, monkeypatch)
    assert [q.get("deidentify") for q in queued] == [True]


async def test_a_folder_share_attached_to_an_account_can_be_taken_back(
    db_session, make_user, record, folder, monkeypatch
):
    """The recipient opens the study in the folder, and stops when the owner
    revokes the share."""
    owner, _patient, study, _inst = record
    doctor = await _recipient(db_session, make_user)
    link_id, _queued = await _share_folder(db_session, owner, folder, monkeypatch)
    link = (
        await db_session.execute(select(ShareLink).where(ShareLink.id == uuid.UUID(link_id)))
    ).scalar_one()
    grant = (await db_session.execute(select(Grant).where(Grant.id == link.grant_id))).scalar_one()
    await transfer_link_to_account(
        db_session, link=link, grant=grant, user=doctor, now=datetime.now(UTC)
    )
    await db_session.commit()
    assert await can(db_session, user=doctor, action=READ_METADATA, study=study)

    async with client_as(db_session, owner) as client:
        r = await client.delete(f"/api/share-links/{link_id}")
    assert r.status_code in (200, 204), r.text
    assert not await can(db_session, user=doctor, action=READ_METADATA, study=study)
