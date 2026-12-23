"""The email a doctor or a relative gets when something is shared with them."""

from __future__ import annotations

from datetime import date

import pytest

from bvphoenix.services.email import build_share_invitation_email

# Observed on 81efef7: a whole record was announced as "uno studio DICOM", with
# "PS3.15 Basic Profile", "2027-01-21 18:43 UTC", and no word about the password
# the recipient was about to be asked for.
_JARGON = ("DICOM", "PS3.15", "tag", "metadat", "pseudon", "audit", "UTC")


def _mail(**over):
    args = {
        "to": "doctor@example.org",
        "recipient_name": None,
        "grantor_name": "Ada",
        "shared_kind": "patient",
        "shared_label": None,
        "landing_url": "https://example.org/shared/t/info",
        "expires_on": date(2027, 1, 21),
        "deidentified": True,
        "password_protected": True,
        "locale": "it",
    }
    return build_share_invitation_email(**{**args, **over})


@pytest.mark.parametrize("locale", ["it", "en"])
@pytest.mark.parametrize("kind", ["study", "patient", "folder"])
def test_it_is_written_for_someone_who_never_heard_of_the_service(locale, kind):
    mail = _mail(locale=locale, shared_kind=kind)
    assert mail.subject.startswith("Ada ")
    for word in _JARGON:
        assert word not in mail.subject + mail.body_text
    assert "https://example.org/shared/t/info" in mail.body_text


def test_each_kind_is_named_for_what_it_is():
    subjects = {k: _mail(shared_kind=k).subject for k in ("study", "patient", "folder")}
    assert "esame" in subjects["study"]
    assert "fascicolo" in subjects["patient"]
    assert "cartella" in subjects["folder"]


def test_the_password_and_the_expiry_are_announced_only_when_they_exist():
    with_both = _mail().body_text
    assert "password" in with_both
    assert "21 gennaio 2027" in with_both
    without = _mail(password_protected=False, expires_on=None).body_text
    assert "password" not in without
    assert "smette" not in without


def test_it_says_whether_the_name_was_removed():
    assert "nome del paziente" in _mail().body_text
    assert "nome del paziente" not in _mail(deidentified=False).body_text
