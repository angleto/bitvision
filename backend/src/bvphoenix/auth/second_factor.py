"""Checking a second factor: a TOTP code, or a one-shot backup code.

Lives under ``auth`` rather than in the MFA routes because more than one
way of signing in asks for it (``/auth/login-mfa``, and the guest
session's ``/share-sessions/attach``), and ``auth.password_login``, which
those routes share, must be able to call it without importing a router.
Moved here unchanged from ``api/mfa.py``.
"""

from __future__ import annotations

import pyotp

from bvphoenix.auth.passwords import verify_password
from bvphoenix.db.models import User

# TOTP verification window in 30s steps. 1 covers typical clock skew.
TOTP_VALID_WINDOW = 1


def verify_totp(secret: str | None, code: str) -> bool:
    """Constant-ish-time verify. Returns False for missing secret."""
    if not secret:
        return False
    code = (code or "").strip()
    if not code:
        return False
    totp = pyotp.TOTP(secret)
    return bool(totp.verify(code, valid_window=TOTP_VALID_WINDOW))


def _consume_backup_code(user: User, code: str) -> bool:
    """If ``code`` matches one of the user's backup-code hashes, remove
    the hash from the array and return True. Returns False otherwise."""
    hashes = user.backup_codes_hash or []
    if not hashes:
        return False
    normalized = code.strip().upper()
    for i, h in enumerate(hashes):
        if verify_password(normalized, h):
            # SQLAlchemy needs a new list for mutation tracking on
            # ARRAY columns — in-place edits don't flip is_modified.
            user.backup_codes_hash = hashes[:i] + hashes[i + 1 :]
            return True
    return False


def verify_mfa_code(user: User, code: str) -> bool:
    """Verify either a TOTP code or a backup code. Consumes the backup
    code if one is matched. Caller must ``await db.commit()``."""
    if verify_totp(user.mfa_secret, code):
        return True
    return _consume_backup_code(user, code)
