"""A folder of a record always hangs from the record's root.

The record's tree lists what is under the root. The root is created lazily,
with the first document, and a folder could be stored with a patient and no
parent, so in two cases it vanished with everything filed in it while the API
had answered 201:

* created with no parent on a record that has a root, which is what an AI
  assistant that does not name a parent did, through either folder route;
* created on a new record, before its first document: shown until the root
  appeared, and never again after.

The rule goes in the trigger that already gives a folder its patient (0037),
for the reason written there: three places create folders, and a check in one
of them was bypassed by the next. The root adopts the folders that were
waiting for it. The last statement puts the folders already lost back where
people can find them.

It can run before or after the rollout: the former code reads the result
correctly. The downgrade restores the function of 0037 and leaves the folders
where they are, because which ones used to be lost is not recorded.

Revision ID: 0060_folders_without_a_parent
Revises: 0059_manager_deletes_and_shares
"""

from __future__ import annotations

from alembic import op

revision = "0060_folders_without_a_parent"
down_revision = "0059_manager_deletes_and_shares"
branch_labels = None
depends_on = None

# The function of 0037, with a place for what happens to a folder that names
# no parent.
_INHERIT = """
CREATE OR REPLACE FUNCTION public.folders_inherit_patient_id() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    DECLARE
        parent_pid uuid;
    BEGIN
        IF NEW.parent_folder_id IS NOT NULL THEN
            SELECT patient_id INTO parent_pid
            FROM public.folders
            WHERE id = NEW.parent_folder_id;

            IF NEW.patient_id IS NULL THEN
                -- Inherit: a folder under a parent belongs to the parent's
                -- patient (or stays NULL for personal-workspace nesting).
                NEW.patient_id := parent_pid;
            ELSIF NEW.patient_id IS DISTINCT FROM parent_pid THEN
                -- Reject cross-patient (or patient-under-workspace) nesting.
                RAISE EXCEPTION
                    'folder_patient_mismatch: folder patient_id % must equal parent % patient_id %',
                    NEW.patient_id, NEW.parent_folder_id, parent_pid
                    USING ERRCODE = 'check_violation';
            END IF;
        /*NO_PARENT*/
        END IF;
        RETURN NEW;
    END;
    $$
"""

_NO_PARENT_IS_THE_ROOT = """
        ELSIF NEW.patient_id IS NOT NULL AND NOT NEW.is_root THEN
            -- "In this record, nowhere in particular" is the record's root.
            -- Still NULL when the record has no root yet: the root adopts
            -- the folder when it is created.
            SELECT id INTO NEW.parent_folder_id
            FROM public.folders
            WHERE patient_id = NEW.patient_id AND is_root;
"""


def upgrade() -> None:
    op.execute(_INHERIT.replace("/*NO_PARENT*/", _NO_PARENT_IS_THE_ROOT))
    op.execute(
        """
        CREATE FUNCTION public.folders_root_adopts() RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                UPDATE public.folders
                SET parent_folder_id = NEW.id
                WHERE patient_id = NEW.patient_id
                  AND parent_folder_id IS NULL
                  AND NOT is_root;
                RETURN NULL;
            END;
            $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_folders_root_adopts AFTER INSERT ON public.folders
        FOR EACH ROW WHEN (NEW.is_root) EXECUTE FUNCTION public.folders_root_adopts()
        """
    )
    op.execute(
        """
        UPDATE public.folders AS f
        SET parent_folder_id = root.id
        FROM public.folders AS root
        WHERE f.parent_folder_id IS NULL
          AND NOT f.is_root
          AND f.patient_id = root.patient_id
          AND root.is_root
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_folders_root_adopts ON public.folders")
    op.execute("DROP FUNCTION public.folders_root_adopts()")
    op.execute(_INHERIT.replace("/*NO_PARENT*/", ""))
