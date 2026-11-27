"""Reports and consultations are report_contents, wherever they are looked up.

v3 dropped the ``Report`` (attached to a study) and ``Consultation``
tables: both are ``report_contents`` rows on a clinical event, a
consultation being the ``canonical_synthesis`` authority. Three places
still named the dropped classes, and ruff did not say so because
undefined names (F821) were ignored for the whole backend:

* filing a report or a consultation into a patient's folder
  (``api.patient_tree._item_belongs_to_patient``);
* validating an ``@report:`` or ``@consultation:`` mention
  (``services.evidence_links``);
* summarising a series, which reads its study's reports
  (``services.summarizer``).

Each raised NameError, so the request answered 500. Observed on
b4c06a6, 2026-11-27, Postgres 16: all four tests below fail with
``NameError: name 'Report'`` / ``'Consultation' is not defined``.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from bvphoenix.api.patient_tree import _item_belongs_to_patient
from bvphoenix.db.models import ClinicalEvent, Patient, ReportContent
from bvphoenix.services.evidence_links import validate_mentions_or_raise
from bvphoenix.services.summarizer import _hash_series

from .conftest import skip_if_no_db

pytestmark = [pytest.mark.asyncio, skip_if_no_db]


async def _report(db, event: ClinicalEvent, owner, *, authority: str, status: str = "endorsed"):
    rc = ReportContent(
        id=uuid.uuid4(),
        clinical_event_id=event.id,
        authority_id=authority,
        status=status,
        language="it",
        title="Referto",
        narrative_md="Nessuna lesione.",
        structured_fields={},
        created_by_subject_id=owner.subject_id,
        author_kind="human",
    )
    db.add(rc)
    await db.commit()
    return rc


async def _event_of(db, study) -> ClinicalEvent:
    return (
        await db.execute(select(ClinicalEvent).where(ClinicalEvent.id == study.clinical_event_id))
    ).scalar_one()


async def _patient_of(db, study) -> Patient:
    return (await db.execute(select(Patient).where(Patient.id == study.patient_id))).scalar_one()


async def test_a_report_files_into_its_own_patients_folder_only(db_session, make_user, make_study):
    owner = await make_user()
    mine, _ = await make_study(owner)
    theirs, _ = await make_study(owner)
    report = await _report(
        db_session, await _event_of(db_session, mine), owner, authority="original"
    )
    synthesis = await _report(
        db_session,
        await _event_of(db_session, mine),
        owner,
        authority="canonical_synthesis",
        status="draft",
    )
    patient = await _patient_of(db_session, mine)
    other = await _patient_of(db_session, theirs)

    assert await _item_belongs_to_patient(db_session, "report", report.id, patient)
    assert not await _item_belongs_to_patient(db_session, "report", report.id, other)
    assert await _item_belongs_to_patient(db_session, "consultation", synthesis.id, patient)
    # A consultation is the synthesis authority; another report is not one.
    assert not await _item_belongs_to_patient(db_session, "consultation", report.id, patient)


async def test_a_mention_of_a_report_is_checked_against_the_patient(
    db_session, make_user, make_study
):
    from fastapi import HTTPException

    owner = await make_user()
    mine, _ = await make_study(owner)
    theirs, _ = await make_study(owner)
    report = await _report(
        db_session, await _event_of(db_session, mine), owner, authority="original"
    )

    ok = await validate_mentions_or_raise(
        db_session, patient_id=mine.patient_id, body=f"see @report:{report.id}"
    )
    assert [m.kind for m in ok] == ["report"]
    with pytest.raises(HTTPException) as refused:
        await validate_mentions_or_raise(
            db_session, patient_id=theirs.patient_id, body=f"see @report:{report.id}"
        )
    assert refused.value.status_code == 422


async def test_a_mention_of_a_consultation_is_checked_against_the_patient(
    db_session, make_user, make_study
):
    from fastapi import HTTPException

    owner = await make_user()
    mine, _ = await make_study(owner)
    theirs, _ = await make_study(owner)
    synthesis = await _report(
        db_session,
        await _event_of(db_session, mine),
        owner,
        authority="canonical_synthesis",
        status="draft",
    )
    await validate_mentions_or_raise(
        db_session, patient_id=mine.patient_id, body=f"@consultation:{synthesis.id}"
    )
    with pytest.raises(HTTPException):
        await validate_mentions_or_raise(
            db_session, patient_id=theirs.patient_id, body=f"@consultation:{synthesis.id}"
        )


async def test_a_series_summary_follows_its_studys_reports(db_session, make_user, make_study):
    """The cache key changes when the study gets a report, and one that
    no longer stands (a stale original) does not count."""
    owner = await make_user()
    study, series = await make_study(owner)
    event = await _event_of(db_session, study)
    before = await _hash_series(db_session, series)
    await _report(db_session, event, owner, authority="original", status="stale")
    assert await _hash_series(db_session, series) == before
    await _report(db_session, event, owner, authority="original")
    assert await _hash_series(db_session, series) != before
