"""Which patients an AI assistant reaches, carried for one request.

An assistant's credential resolves to its owner, so every permission
check would otherwise answer with the owner's reach. The door that lets
an assistant in (``auth.deps``) pins the assistant's patient set on the
owner's row for the request, and ``services.permissions`` narrows to it
first, before the admin and ownership shortcuts: a patient outside the
set is out of reach whatever the owner may do. Endpoints that reach
patient data without going through ``services.permissions`` still need
``enforce_agent_patient_scope``.

What this does not cover: the narrowing is application-side only. Row
level security sees the owner and does not know an assistant is acting.
The attribute lives on the ORM instance of the owner, which belongs to
the request's session and dies with it, as ``_share_grant`` does.
"""

from __future__ import annotations

import uuid

from bvphoenix.db.models import User


def assistant_patients(user: User | None) -> frozenset[uuid.UUID] | None:
    """The patients an AI assistant acting for ``user`` was granted, or
    ``None`` when no assistant is acting for ``user``."""
    if user is None:
        return None
    return getattr(user, "_assistant_patients", None)


def narrow_to_assistant_patients(user: User, patient_ids: set[uuid.UUID]) -> None:
    """Pin the patient set of the assistant acting for ``user`` for the
    rest of the request (see :func:`assistant_patients`)."""
    user._assistant_patients = frozenset(patient_ids)  # type: ignore[attr-defined]  # transient, per request, as _share_grant


def within_assistant_reach(user: User | None, patient_id: uuid.UUID | None) -> bool:
    """Whether an object of ``patient_id`` is within reach of the
    assistant acting for ``user``; always true for a person.

    An object of no patient (a personal folder, an upload session or a
    job with no patient, an account-wide export) belongs to the owner's
    account, not to any patient granted to the assistant, so it is out
    of reach. For routes that check ownership by hand rather than
    through ``services.permissions``.
    """
    reach = assistant_patients(user)
    return reach is None or (patient_id is not None and patient_id in reach)
