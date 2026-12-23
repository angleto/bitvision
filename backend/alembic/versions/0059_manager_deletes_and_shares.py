"""A manager's grant carries what the interface says a manager may do.

The web app described the manager level as full control, sharing and
deletion included. The stored bundle had ``share`` but never ``delete``,
and carried ``transfer:ownership``, which nothing read. The routes then
compared the caller with the record's owner by hand and refused both, so
the mismatch did not show. Now that the routes ask for the permission,
the grants already issued need the bundle a new one gets
(``services.access_levels.MANAGER_PERMS``): ``delete`` added,
``transfer:ownership`` removed, because it now guards naming the patient
as a holder, which stays with the holders.

A manager grant is recognised by the bundle it was issued with. A link
nobody has attached to an account gains nothing: a session opened from a
link never shares nor deletes, whatever its grant says.

Compatible with the code before it, which never reads ``delete`` from a
grant to allow anything it then lets through. The downgrade restores the
former bundle.

Revision ID: 0059_manager_deletes_and_shares
Revises: 0058_assistants_retired_not_removed
"""

from __future__ import annotations

from alembic import op

revision = "0059_manager_deletes_and_shares"
down_revision = "0058_assistants_retired_not_removed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE grants
        SET permissions = array_append(
            array_remove(array_remove(permissions, 'transfer:ownership'), 'delete'), 'delete')
        WHERE permissions @> ARRAY['write:report', 'share', 'share:delegate', 'transfer:ownership']::varchar[]
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE grants
        SET permissions = array_append(array_remove(permissions, 'delete'), 'transfer:ownership')
        WHERE permissions @> ARRAY['write:report', 'share', 'share:delegate', 'delete']::varchar[]
        """
    )
