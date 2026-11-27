"""A contact change is a change to the fascicolo, and leaves a commit.

The three per-contact endpoints used to write ``patient_contacts`` and
nothing else, so the patient's ETag never moved when a contact changed:
a client holding a read from before could ``PATCH /api/patients/{id}``
with a valid ``If-Match`` and overwrite a contact change it had never
seen. Migration 0050 admits ``patient_contact`` to the versioned kinds
and the endpoints now commit on the patient's chain.

The commit carries no values: no label, email, phone or notes. A
contact can be deleted and the version store is append-only, so a value
written there would outlive the delete.
"""

from __future__ import annotations

import json
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.db.models import Grant, Patient, PatientContact
from bvphoenix.db.models.versioning import EntityObject

from .conftest import client_as, skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]

SECRETS = ("Zia Teresa Marker", "teresa.marker@example.com", "+39 333 9876543", "nota privata")


@pytest_asyncio.fixture
async def make_patient(db_session: AsyncSession):
    created: list[uuid.UUID] = []

    async def _make(owner_subject_id: uuid.UUID) -> Patient:
        p = Patient(display_name="Versioned Contacts", managed_by_subject_id=owner_subject_id)
        db_session.add(p)
        await db_session.flush()
        created.append(p.id)
        await db_session.commit()
        return p

    yield _make

    for pid in created:
        await db_session.execute(Grant.__table__.delete().where(Grant.resource_id == pid))
        await db_session.execute(
            PatientContact.__table__.delete().where(PatientContact.patient_id == pid)
        )
        await db_session.execute(Patient.__table__.delete().where(Patient.id == pid))
    await db_session.commit()


async def _etag(client, patient_id) -> str | None:
    resp = await client.get(f"/api/patients/{patient_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()["etag"]


async def test_every_contact_change_moves_the_patient_etag(
    db_session: AsyncSession, make_user, make_patient
) -> None:
    owner = await make_user()
    patient = await make_patient(owner.subject_id)

    async with client_as(db_session, owner) as client:
        before = await _etag(client, patient.id)

        created = await client.post(
            f"/api/patients/{patient.id}/contacts",
            json={
                "label": SECRETS[0],
                "email": SECRETS[1],
                "phone": SECRETS[2],
                "notes": SECRETS[3],
            },
        )
        assert created.status_code == 201, created.text
        contact_id = created.json()["id"]
        after_add = await _etag(client, patient.id)
        assert after_add and after_add != before, "adding a contact must move the ETag"

        edited = await client.patch(
            f"/api/patients/{patient.id}/contacts/{contact_id}",
            json={"phone": "+39 333 0000000"},
        )
        assert edited.status_code == 200, edited.text
        after_edit = await _etag(client, patient.id)
        assert after_edit != after_add, "editing a contact must move the ETag"

        # A second edit of the same field gives the same value-free
        # payload; it must still be a commit, or the ETag would not move.
        again = await client.patch(
            f"/api/patients/{patient.id}/contacts/{contact_id}",
            json={"phone": "+39 333 1111111"},
        )
        assert again.status_code == 200, again.text
        after_second_edit = await _etag(client, patient.id)
        assert after_second_edit != after_edit, "a second edit of the same field is a change too"

        removed = await client.delete(f"/api/patients/{patient.id}/contacts/{contact_id}")
        assert removed.status_code == 204, removed.text
        assert await _etag(client, patient.id) != after_second_edit, "removal must move the ETag"


async def test_the_version_history_holds_no_contact_values(
    db_session: AsyncSession, make_user, make_patient
) -> None:
    owner = await make_user()
    patient = await make_patient(owner.subject_id)

    async with client_as(db_session, owner) as client:
        created = await client.post(
            f"/api/patients/{patient.id}/contacts",
            json={
                "label": SECRETS[0],
                "email": SECRETS[1],
                "phone": SECRETS[2],
                "notes": SECRETS[3],
            },
        )
        assert created.status_code == 201, created.text
        contact_id = created.json()["id"]

    objects = (
        (
            await db_session.execute(
                select(EntityObject).where(EntityObject.entity_kind == "patient_contact")
            )
        )
        .scalars()
        .all()
    )
    mine = [o for o in objects if (o.payload or {}).get("id") == contact_id]
    assert mine, "the add must have written a patient_contact object"
    for obj in mine:
        text = json.dumps(obj.payload)
        for secret in SECRETS:
            assert secret not in text, f"{secret!r} leaked into the append-only store"
        assert obj.payload["has_email"] is True
        assert obj.payload["has_phone"] is True
