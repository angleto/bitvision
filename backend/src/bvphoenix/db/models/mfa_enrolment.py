"""One-time links that let an admin enrol the second factor.

An admin who has not enrolled MFA while ``require_mfa_for_admin`` is on
proves the password at ``/auth/login`` and is mailed one of these. The
link, not the password, opens the ``mfa_enrolment`` session (migration
0052): with the password alone, whoever had stolen it could register
their own authenticator and become that admin. The link adds the
mailbox, the same proof the account was verified with.

Only the SHA-256 of the token is stored. Single use, fifteen minutes.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Text, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from bvphoenix.db.base import Base
from bvphoenix.db.models._common import uuid_pk

# How long the mailed link works.
MFA_ENROLMENT_LINK_SECONDS: int = 15 * 60

# At most one link per account per this long, however many times the
# password is typed: the mail is the expensive, visible part.
MFA_ENROLMENT_LINK_MIN_INTERVAL_SECONDS: int = 5 * 60


class MfaEnrolmentToken(Base):
    __tablename__ = "mfa_enrolment_tokens"

    id: Mapped[uuid.UUID] = uuid_pk()
    user_subject_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.subject_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


__all__ = [
    "MFA_ENROLMENT_LINK_MIN_INTERVAL_SECONDS",
    "MFA_ENROLMENT_LINK_SECONDS",
    "MfaEnrolmentToken",
]
