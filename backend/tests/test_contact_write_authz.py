"""Who may add, edit or remove the contacts of a health record.

The three per-contact endpoints once refused a caller only when they held
neither ``delete`` nor ``read:metadata``: anybody who could *read* the
patient could write its contacts. Measured on 0adc53d's successor
f1f88a8 with a viewer grant and with a share-link session (the PUBLIC
subject carrying a viewer grant): add 201, edit 200, delete 204. A
contact carries the delegation pointers, so the delete also let a
read-only visitor revoke somebody's delegation with
``revoke_delegation=true``.

Writing a contact is therefore deciding who gets in (``share:delegate``),
like the delegation routes in the same module. The holder has it and so
does a manager, whom the web app promises sharing; a viewer, an editor
and a guest from a link do not.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bvphoenix.auth.tokens import issue_access_token
from bvphoenix.db.models import Grant, Patient, PatientContact, Subject, User
from bvphoenix.db.models.sharing import PUBLIC_SUBJECT_ID
from bvphoenix.services.access_levels import EDITOR_PERMS, MANAGER_PERMS, VIEWER_PERMS

from .conftest import client_as, client_as_bearer, skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]


@pytest_asyncio.fixture
async def record(db_session: AsyncSession):
    """A patient with one contact, and factories for people and grants.

    It creates and removes its own users instead of using ``make_user``,
    because the grants reference them and the two teardowns would
    otherwise race on the order: subjects cannot go before their grants.
    """
    people: list[uuid.UUID] = []

    async def person() -> User:
        sid = uuid.uuid4()
        db_session.add(Subject(id=sid, kind="user", display_name=f"authz-{sid}"))
        await db_session.flush()
        user = User(subject_id=sid, email=f"authz-{sid.hex[:12]}@example.com")
        db_session.add(user)
        await db_session.commit()
        people.append(sid)
        return user

    owner = await person()
    patient = Patient(display_name="Contacts Authz", managed_by_subject_id=owner.subject_id)
    db_session.add(patient)
    await db_session.flush()
    contact = PatientContact(
        patient_id=patient.id, label="Existing", email=f"c-{uuid.uuid4().hex[:8]}@example.com"
    )
    db_session.add(contact)
    await db_session.commit()
    # Plain values: the ORM attributes expire on every commit below.
    pid = patient.id

    async def grant(grantee_subject_id, permissions) -> Grant:
        g = Grant(
            resource_kind="patient",
            resource_id=pid,
            grantor_subject_id=owner.subject_id,
            grantee_subject_id=grantee_subject_id,
            permissions=sorted(permissions),
        )
        db_session.add(g)
        await db_session.commit()
        return g

    yield owner, patient, contact, grant, person

    await db_session.rollback()
    await db_session.execute(Grant.__table__.delete().where(Grant.resource_id == pid))
    await db_session.execute(
        PatientContact.__table__.delete().where(PatientContact.patient_id == pid)
    )
    await db_session.execute(Patient.__table__.delete().where(Patient.id == pid))
    for sid in people:
        await db_session.execute(Subject.__table__.delete().where(Subject.id == sid))
    await db_session.commit()


async def _writes(client, patient, contact) -> dict[str, int]:
    base = f"/api/patients/{patient.id}/contacts"
    return {
        "add": (await client.post(base, json={"label": "Added"})).status_code,
        "edit": (await client.patch(f"{base}/{contact.id}", json={"label": "Edited"})).status_code,
        "delete": (
            await client.delete(f"{base}/{contact.id}", params={"revoke_delegation": "true"})
        ).status_code,
    }


async def _unchanged(db: AsyncSession, patient, contact) -> None:
    rows = (
        (
            await db.execute(
                select(PatientContact)
                .where(PatientContact.patient_id == patient.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    assert [(r.id, r.label) for r in rows] == [(contact.id, "Existing")]


@pytest.mark.parametrize(
    "level,perms",
    [("viewer", VIEWER_PERMS), ("editor", EDITOR_PERMS)],
)
async def test_who_does_not_manage_access_cannot_write_contacts(
    db_session: AsyncSession, record, level, perms
) -> None:
    _owner, patient, contact, grant, person = record
    grantee = await person()
    await grant(grantee.subject_id, perms)

    async with client_as(db_session, grantee) as client:
        codes = await _writes(client, patient, contact)
        # Still allowed to read them: this is about writing only.
        listed = await client.get(f"/api/patients/{patient.id}/contacts")

    assert codes == {"add": 403, "edit": 403, "delete": 403}, (level, codes)
    assert listed.status_code == 200, listed.text
    await _unchanged(db_session, patient, contact)


async def test_a_manager_writes_contacts(db_session: AsyncSession, record) -> None:
    _owner, patient, contact, grant, person = record
    grantee = await person()
    await grant(grantee.subject_id, MANAGER_PERMS)

    async with client_as(db_session, grantee) as client:
        codes = await _writes(client, patient, contact)

    assert codes == {"add": 201, "edit": 200, "delete": 204}, codes


@pytest.mark.parametrize("perms", [VIEWER_PERMS, MANAGER_PERMS])
async def test_a_share_link_visitor_cannot_write_contacts(
    db_session: AsyncSession, record, perms
) -> None:
    _owner, patient, contact, grant, _person = record
    g = await grant(PUBLIC_SUBJECT_ID, perms)
    token = issue_access_token(
        subject_id=PUBLIC_SUBJECT_ID, email="shared-link", is_admin=False, grant_id=g.id
    )

    async with client_as_bearer(db_session, token) as client:
        codes = await _writes(client, patient, contact)

    assert all(code in (401, 403) for code in codes.values()), codes
    await _unchanged(db_session, patient, contact)


async def test_the_owner_still_can(db_session: AsyncSession, record) -> None:
    owner, patient, contact, _grant, _person = record
    async with client_as(db_session, owner) as client:
        codes = await _writes(client, patient, contact)
    assert codes == {"add": 201, "edit": 200, "delete": 204}, codes


async def test_a_link_visitor_does_not_read_the_people_of_a_record(
    db_session: AsyncSession, record
) -> None:
    """The contacts are the family's names, addresses and roles. Seen failing
    on 7ec0793, 2026-12-23: a visitor holding a link received them all."""
    _owner, patient, contact, grant, person = record
    pid, label = patient.id, contact.label
    g = await grant(PUBLIC_SUBJECT_ID, VIEWER_PERMS)
    token = issue_access_token(
        subject_id=PUBLIC_SUBJECT_ID, email="shared-link", is_admin=False, grant_id=g.id
    )
    async with client_as_bearer(db_session, token) as client:
        opened = await client.get(f"/api/patients/{pid}")
        listed = await client.get(f"/api/patients/{pid}/contacts")
        index = await client.get(f"/api/patients/{pid}/index")
    assert opened.status_code == 200, opened.text
    assert opened.json()["contacts"] == []
    assert listed.json() == []
    assert index.status_code == 200, index.text
    assert index.json()["patient"]["contacts"] == []

    # Somebody let in by name still sees who else is.
    doctor = await person()
    await grant(doctor.subject_id, VIEWER_PERMS)
    async with client_as(db_session, doctor) as client:
        opened = await client.get(f"/api/patients/{pid}")
    assert [c["label"] for c in opened.json()["contacts"]] == [label]


async def test_who_runs_the_record_sees_the_links_others_made_on_it(
    db_session: AsyncSession, record
) -> None:
    """Seen failing on 7ec0793, 2026-12-23: the listing the app shows returned
    only the caller's own links, so the owner of a record never learned of a
    link a manager had opened on it."""
    owner, patient, _contact, grant, person = record
    pid = patient.id
    manager, viewer = await person(), await person()
    await grant(manager.subject_id, MANAGER_PERMS)
    await grant(viewer.subject_id, VIEWER_PERMS)
    async with client_as(db_session, manager) as client:
        made = await client.post(
            f"/api/patients/{pid}/share",
            json={
                "access_level": "viewer",
                "expires_in_hours": 24,
                "target": {"kind": "link_public"},
            },
        )
    assert made.status_code == 201, made.text

    async def listed(user) -> list[dict]:
        async with client_as(db_session, user) as client:
            r = await client.get(f"/api/share-links?patient_id={pid}")
        assert r.status_code == 200, r.text
        return r.json()["items"]

    seen = await listed(owner)
    assert [i["id"] for i in seen] == [made.json()["id"]]
    assert seen[0]["grantor_name"].startswith("authz-")
    assert await listed(viewer) == []
