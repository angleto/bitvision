"""The password the server picks for a share link, and how it is checked.

It is read aloud, or copied from a phone screen, by people who are not at
ease with computers: one case, no character that looks like another (i, l,
o, 0, 1), groups of four. 31 symbols, 12 of them: about 59 bits. Until
2026-12-23 it was 24 mixed-case characters, with a second generator for
delegations that also used ``_``, and nobody could dictate either.

It has to resist guessing by somebody who already holds the link, itself a
256-bit secret, at ``SHARE_VERIFY_LIMIT`` a minute, and an offline search over
its bcrypt hash. It is not long enough for a fast hash.
"""

from __future__ import annotations

import re
import secrets

from bvphoenix.auth.passwords import verify_password

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_GROUP = 4
_LENGTH = 12


def _grouped(chars: str) -> str:
    return "-".join(chars[i : i + _GROUP] for i in range(0, len(chars), _GROUP))


def generate_share_password() -> str:
    return _grouped("".join(secrets.choice(ALPHABET) for _ in range(_LENGTH)))


def share_password_matches(supplied: str, password_hash: str) -> bool:
    """As typed first, since a password the grantor chose is compared exactly;
    then as a generated one is written, for whoever typed it in capitals, with
    spaces or without the hyphens."""
    as_generated = _grouped(re.sub(r"[^a-z0-9]", "", supplied.lower()))
    return any(
        verify_password(form, password_hash) for form in dict.fromkeys((supplied, as_generated))
    )
