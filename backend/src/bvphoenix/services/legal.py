"""The terms of service and the privacy policy, as the platform publishes them.

Why they live in the backend
----------------------------

A consent is worth what can be shown about it: which text the person was
shown, in which version, and that they said yes to it. The backend records
the consent, so it has to know the version in force, and has to be able to
refuse an acceptance given on a page that showed an older one. The frontend
is deployed on its own, so a copy of the texts there could disagree with the
backend's. The texts are therefore files of this package
(``bvphoenix/legal/<kind>.<lang>.md``), served by ``GET /api/legal``, and the
pages ``/terms`` and ``/privacy`` render what the backend serves.

Each file opens with a front matter::

    ---
    version: 2026-11-27
    status: draft | in_force
    ---

Both languages of a document carry the same version, checked at load. A
version is never edited in place: a changed text is a new version, so a
recorded acceptance always names the text it was given to.

``status: draft`` means the text has not been reviewed and does not bind
anybody yet. While any required document is a draft the explicit
acceptance is not asked for and consent is recorded as before
(``services.mailbox_proof``). Marking both ``in_force`` is what turns the
acceptance on, and is a decision for whoever answers for the texts.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from bvphoenix.db.models.gdpr import REQUIRED_CONSENT_KINDS

LEGAL_DIR = Path(__file__).resolve().parent.parent / "legal"
LANGUAGES: tuple[str, ...] = ("it", "en")
# The consent kind each document is accepted under.
DOCUMENT_KINDS: tuple[str, ...] = REQUIRED_CONSENT_KINDS
STATUSES: tuple[str, ...] = ("draft", "in_force")


@dataclass(frozen=True)
class LegalDocument:
    kind: str
    lang: str
    version: str
    status: str
    body_md: str


def _parse(kind: str, lang: str, raw: str) -> LegalDocument:
    if not raw.startswith("---\n"):
        raise ValueError(f"{kind}.{lang}.md: missing front matter")
    head, _, body = raw[4:].partition("\n---\n")
    meta = {}
    for line in head.splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    version, status = meta.get("version", ""), meta.get("status", "")
    if not version:
        raise ValueError(f"{kind}.{lang}.md: no version")
    if status not in STATUSES:
        raise ValueError(f"{kind}.{lang}.md: status must be one of {STATUSES}")
    return LegalDocument(kind, lang, version, status, body.lstrip("\n"))


@lru_cache(maxsize=1)
def documents() -> dict[tuple[str, str], LegalDocument]:
    """Every document in every language, checked: both languages present,
    same version and status. Raises ``ValueError`` otherwise, which the
    startup check turns into a refusal to serve."""
    out: dict[tuple[str, str], LegalDocument] = {}
    for kind in DOCUMENT_KINDS:
        for lang in LANGUAGES:
            path = LEGAL_DIR / f"{kind}.{lang}.md"
            out[(kind, lang)] = _parse(kind, lang, path.read_text(encoding="utf-8"))
        first, *rest = (out[(kind, lang)] for lang in LANGUAGES)
        for other in rest:
            if (other.version, other.status) != (first.version, first.status):
                raise ValueError(
                    f"{kind}: {first.lang} is {first.version}/{first.status}, "
                    f"{other.lang} is {other.version}/{other.status}"
                )
    return out


def document(kind: str, lang: str) -> LegalDocument:
    lang = lang if lang in LANGUAGES else LANGUAGES[0]
    return documents()[(kind, lang)]


def current_versions() -> dict[str, str]:
    """The version of each required document, by consent kind."""
    return {kind: documents()[(kind, LANGUAGES[0])].version for kind in DOCUMENT_KINDS}


def acceptance_required() -> bool:
    """Whether an explicit acceptance is asked for: only once every
    required document is in force."""
    return all(documents()[(kind, LANGUAGES[0])].status == "in_force" for kind in DOCUMENT_KINDS)


__all__ = [
    "DOCUMENT_KINDS",
    "LANGUAGES",
    "LegalDocument",
    "acceptance_required",
    "current_versions",
    "document",
    "documents",
]
