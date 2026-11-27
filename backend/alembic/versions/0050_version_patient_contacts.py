"""Let a contact change appear in the fascicolo's version history.

``entity_objects.entity_kind`` is a closed set enforced by
``ck_entity_objects_kind``, generated from
``db.models.versioning.ENTITY_KINDS``. Contacts were never a member, so
the three per-contact endpoints wrote to ``patient_contacts`` and left
no commit behind. That cost two things:

* the fascicolo history did not show who touched the contact list, which
  matters most for the writes it was least able to show — an agent's,
  which the platform is supposed to attribute visibly;
* the patient ETag never moved when a contact changed, so a client
  holding a stale read could ``PATCH /api/patients/{id}`` with a valid
  ``If-Match`` and silently overwrite a contact change it had never
  seen. The replace-all diff makes that a real sequence rather than a
  theoretical one.

``api/patients/_shared._patient_versioning_payload`` already said
contacts were "versioned by their own commits". This migration is the
half of that sentence the schema was missing.

Widening a CHECK is additive and invisible to the code that precedes it:
the old code simply never writes the new value. No two-stage rollout.

What the commits will and will not contain
------------------------------------------

The payload is value-free by construction — no name, no relationship,
no email, no phone. A contact can be deleted, and the version DAG is
append-only: storing the values would mean a deleted contact's details
survived in the record forever, and the delete this release shipped
would be a promise the system does not keep. A contact is also a
pointer to a *third party*, whose erasure rights have no path through
somebody else's fascicolo history. See
``services.patient_contacts.to_versioning_payload``.

Revision ID: 0050_version_patient_contacts
Revises: 0049_patient_contact_email_unique
Create Date: 2026-09-04
"""

from __future__ import annotations

from alembic import op

from bvphoenix.db.models.versioning import ENTITY_KINDS

revision = "0050_version_patient_contacts"
down_revision = "0049_patient_contact_email_unique"
branch_labels = None
depends_on = None

# The value this migration adds. Named rather than diffed so the
# downgrade knows exactly what to take back out, and so a future reader
# can see what changed without cross-referencing two revisions.
_ADDED = "patient_contact"


def _kind_check(kinds: tuple[str, ...]) -> str:
    return "entity_kind IN (" + ",".join(f"'{k}'" for k in kinds) + ")"


def upgrade() -> None:
    op.execute("ALTER TABLE entity_objects DROP CONSTRAINT ck_entity_objects_kind")
    op.execute(
        "ALTER TABLE entity_objects ADD CONSTRAINT ck_entity_objects_kind "
        f"CHECK ({_kind_check(ENTITY_KINDS)})"
    )


def downgrade() -> None:
    """Reversible only until the first contact commit exists.

    ``manifest_entries`` (and each of its sixteen partitions) and
    ``merge_conflicts`` reference ``entity_objects.object_hash`` with ON
    DELETE RESTRICT, so the objects written under the new kind cannot be
    deleted to make room for the narrower CHECK, and leaving them would
    make that CHECK unvalidatable. Both ways out are worse than
    stopping: deleting the referencing manifest entries would tear holes
    in commits that have nothing to do with contacts.

    So this refuses and says what to do instead. Rolling back past this
    revision once contact commits exist means restoring a snapshot.
    """
    remaining = tuple(k for k in ENTITY_KINDS if k != _ADDED)
    op.execute(
        f"""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM entity_objects WHERE entity_kind = '{_ADDED}';
            IF n > 0 THEN
                RAISE EXCEPTION
                    'cannot downgrade: % contact commit object(s) exist and are '
                    'referenced by manifest_entries with ON DELETE RESTRICT. '
                    'Restore from a snapshot taken before this revision instead.', n
                    USING ERRCODE = 'object_not_in_prerequisite_state';
            END IF;
        END $$;
        """
    )
    op.execute("ALTER TABLE entity_objects DROP CONSTRAINT ck_entity_objects_kind")
    op.execute(
        "ALTER TABLE entity_objects ADD CONSTRAINT ck_entity_objects_kind "
        f"CHECK ({_kind_check(remaining)})"
    )
