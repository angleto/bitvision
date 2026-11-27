"""The terms of service and the privacy policy, for the pages that show
them and for the form that asks for their acceptance. Public: anybody
must be able to read what they would be agreeing to. See
``services.legal``."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from bvphoenix.services import legal

router = APIRouter(prefix="/legal", tags=["legal"])


class LegalVersionOut(BaseModel):
    kind: str
    version: str
    status: Literal["draft", "in_force"]


class LegalIndexOut(BaseModel):
    # True once every required document is in force: from then on the
    # password form asks for their acceptance, and the versions below are
    # what it must send back.
    acceptance_required: bool
    documents: list[LegalVersionOut]


class LegalDocumentOut(LegalVersionOut):
    lang: str
    body_md: str


@router.get("", response_model=LegalIndexOut)
async def legal_index() -> LegalIndexOut:
    return LegalIndexOut(
        acceptance_required=legal.acceptance_required(),
        documents=[
            LegalVersionOut(kind=d.kind, version=d.version, status=d.status)
            for d in (legal.document(kind, legal.LANGUAGES[0]) for kind in legal.DOCUMENT_KINDS)
        ],
    )


@router.get("/{kind}", response_model=LegalDocumentOut)
async def legal_document(
    kind: str, lang: str = Query(default="it", max_length=8)
) -> LegalDocumentOut:
    if kind not in legal.DOCUMENT_KINDS:
        raise HTTPException(status_code=404, detail="no such document")
    d = legal.document(kind, lang)
    return LegalDocumentOut(
        kind=d.kind, version=d.version, status=d.status, lang=d.lang, body_md=d.body_md
    )
