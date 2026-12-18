"""The permissions an AI assistant can be granted: one flat catalogue.

Every agent permission is a ``<resource>:<verb>`` pair declared here, and
nowhere else. The settings page offers them, the OAuth consent page
offers them, the authorization server advertises them as
``scopes_supported``, and every agent check in the API names one of them.
The MCP server maps each of its tools to one of these ids and a test
asserts that every id it names exists here.

The catalogue is flat: no scope implies another (holding ``*:write`` or
``documents:download`` does not grant ``*:read`` or ``documents:read``).
An assistant that needs both is granted both.

``sensitive`` scopes publish data outside the system or cross patient
boundaries: the interfaces never preselect them and ask for an explicit
confirmation. ``human_only`` scopes exist so the catalogue names the
capability, but the API refuses them to any agent whatever it holds
(``synthesis:sign``), so they are never offered to an assistant.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ScopeDef:
    id: str
    description: str
    sensitive: bool = False
    human_only: bool = False


SCOPE_CATALOG: tuple[ScopeDef, ...] = (
    # --- Patient identity + demographics --------------------------------------
    ScopeDef("patients:read", "Read patient demographics, contacts, identifiers"),
    ScopeDef("patients:write", "Create / update patient demographics + contacts"),
    ScopeDef(
        "patients:identify",
        "Add / remove external_identifiers entries",
        sensitive=True,
    ),
    # --- Clinical events ------------------------------------------------------
    ScopeDef("events:read", "Read clinical_events, list per patient"),
    ScopeDef(
        "events:write",
        "Create non-imaging clinical events (visit, procedure, admission, "
        "lab batch). Also covers status transitions (confirm/reschedule/"
        "complete/cancel/mark-missed) and time amendments (amend-time, "
        "which corrects a recorded date without moving the status) since "
        "each of those is an audit anchor on the event row itself.",
    ),
    # --- Calendar (planning + ICS subscription) -------------------------------
    ScopeDef(
        "calendar:read",
        "Read the patient calendar feed (planned + completed events) and "
        "export ICS for personal calendar subscription",
    ),
    ScopeDef(
        "calendar:write",
        "Import ICS files into a patient calendar (dry-run + commit)",
    ),
    ScopeDef(
        "calendar:sync",
        "Bind external calendar providers (Google, Apple, CalDAV) to a "
        "patient or user and run bidirectional sync. Reserved for step 4 "
        "of the calendar roadmap.",
        sensitive=True,
    ),
    ScopeDef(
        "calendar:subscribe",
        "Mint or revoke a PUBLIC, revocable iCal subscription URL for a "
        "patient (an HMAC-signed feed an external calendar app can poll "
        "with no login). Sensitive: the URL exposes the patient calendar "
        "to anyone who holds it, exactly like a share-link.",
        sensitive=True,
    ),
    # --- Documents (Manifestation) --------------------------------------------
    ScopeDef("documents:read", "List + read document metadata + OCR text"),
    ScopeDef("documents:write", "Update document metadata + content"),
    ScopeDef("documents:ingest", "Upload new documents into a patient fascicolo"),
    ScopeDef(
        "documents:download",
        "Proxy-download the original blob (PDF, DICOM ISO, scan, photo)",
        sensitive=True,
    ),
    ScopeDef("documents:delete", "Soft-delete + restore documents"),
    ScopeDef("documents:merge", "Merge / split document aliases"),
    # --- Patient inbound inbox (fbbf5270) --------------------------------------
    ScopeDef(
        "inbox:read",
        "List + read the patient inbox review queue (staged items, manifests, auto-check verdicts)",
    ),
    ScopeDef(
        "inbox:manage",
        "Mint / relabel / revoke inbound-email capability addresses and "
        "configure trusted senders. Sensitive: an address is a bearer "
        "capability to deliver into the patient's review queue, and a "
        "trusted sender bypasses human review on a clean pass.",
        sensitive=True,
    ),
    ScopeDef(
        "inbox:review",
        "Accept / reject staged inbox items. Accepting writes into the "
        "fascicolo (documents + studies); the review profile is "
        "agent_capable by design, with agent provenance stamped on every "
        "transition.",
        sensitive=True,
    ),
    # --- Public contributions (OpenData publish quarantine) --------------------
    ScopeDef(
        "contributions:read",
        "List + read the public-contribution review queue (submission status + "
        "auto-check verdicts: header de-id, burned-in-pixel risk, malware, CSAM).",
    ),
    ScopeDef(
        "contributions:review",
        "Reject public-contribution submissions to the OpenData library. "
        "Accepting (publishing PHI-bearing imaging to the public web) is "
        "human-only by design and refused for agent actors server-side — there "
        "is no agent-accept path.",
        sensitive=True,
        human_only=True,
    ),
    ScopeDef(
        "contributions:label",
        "Read + write the ground-truth burned-in-PHI boxes on a staged "
        "contribution instance (the answer key the automatic pixel redaction's "
        "recall is scored against) and read that recall. A curation write, not "
        "the irreversible publish — agent-capable, but SENSITIVE because a GT box "
        "may carry the PHI text it marks.",
        sensitive=True,
    ),
    # --- Public dataset catalog (OpenData commons, read-only) -----------------
    ScopeDef(
        "catalog:read",
        "Browse the public OpenData dataset catalog: collections, aggregate "
        "counts, license, and citation metadata. Aggregate, attribution-only "
        "data — no PHI — the same surface the public landing page shows.",
    ),
    # --- Report contents (Expression) -----------------------------------------
    ScopeDef("reports:read", "Read report_contents, list per event, citations"),
    ScopeDef(
        "reports:write",
        "Extract a report_content from a document, update content + structured fields",
    ),
    ScopeDef(
        "reports:endorse",
        "Mark an extracted_auto report_content as endorsed (clinician validation)",
        sensitive=True,
    ),
    # --- Canonical synthesis ("Referto BitVision") ----------------------------
    ScopeDef(
        "synthesis:write",
        "Draft / final / reject / supersede a canonical_synthesis report_content",
    ),
    ScopeDef(
        "synthesis:sign",
        "Apply the legally-binding signature to a canonical_synthesis. "
        "STRUCTURALLY HUMAN-ONLY: the backend refuses agent tokens regardless "
        "of scope grant.",
        sensitive=True,
        human_only=True,
    ),
    # --- Provenance lineage ---------------------------------------------------
    ScopeDef(
        "provenance:read",
        "Read append-only lineage of an artefact (audit / explanation)",
    ),
    # --- Cross-patient lookup -------------------------------------------------
    ScopeDef(
        "lookup:external",
        "Lookup patients carrying a given external_identifier (cross-patient, "
        "non-deterministic, returns 0..N candidates).",
        sensitive=True,
    ),
    # --- Sharing -------------------------------------------------------------
    # Mintaging a share-link delegates clinical access to the outside (email,
    # public token, optional autogen password). The backend already gates the
    # mint with enforce_agent_patient_scope + the owner check, but the blast
    # radius of a leaked agent token holding sharing:write is high enough to
    # warrant ``sensitive=True``: the operator must opt in explicitly when
    # consenting the assistant, same posture as ``qna:ask`` and
    # ``lookup:external``.
    ScopeDef(
        "sharing:write",
        "Create / list / update / revoke share-links on studies and folders. "
        "Mintaging a share exposes patient data to the outside.",
        sensitive=True,
    ),
    # --- Fascicolo / study / folder export + tokenised download ---------------
    # Enqueues a Job that bundles a patient's records (studies + DICOM +
    # reports + documents) into a downloadable ZIP and mints the
    # single-use download token that streams it off-platform. Sensitive:
    # the artifact is the patient's full PHI, including raw pixel data,
    # and the token is a bearer capability to fetch it. The backend
    # re-gates every enqueue on owner/admin + the agent's patient scope,
    # and download:dicom is still required for the pixel branch.
    ScopeDef(
        "fascicolo:export",
        "Export a patient / study / folder Health Record to a ZIP and mint "
        "the one-time download token. Egresses full PHI including DICOM.",
        sensitive=True,
    ),
    # The PHR-Bundle export is account-wide, not per-patient: it bundles
    # the WHOLE structured record the platform holds about the token's
    # owner (consents, studies metadata, reports, markers, every managed
    # patient + their documents, audit log) into the portable, versioned
    # open container documented in docs/phr-bundle.md. Distinct blast
    # radius from ``fascicolo:export`` (one patient, DICOM included), so
    # it gets its own grantable scope. No DICOM pixels are egressed.
    ScopeDef(
        "health_record:export",
        "Export the owner's full account as a portable PHR-Bundle (the open, "
        "versioned GDPR Art. 20 container). Egresses all structured PHI text; "
        "no DICOM pixels.",
        sensitive=True,
    ),
    ScopeDef(
        "consent:read",
        "Read the caller's append-only consent ledger: the grant / revoke "
        "history of account-level GDPR consents and per-study training opt-ins, "
        "plus point-in-time proof (GDPR Art. 7(1)). Read-only, self-scoped, no "
        "DICOM pixels.",
    ),
    # --- Annotations + markers ------------------------------------------------
    ScopeDef("annotations:read", "Read in-viewer markers / annotations"),
    ScopeDef("annotations:write", "Create / update / delete in-viewer markers + annotations"),
    # --- Findings (structured, coded clinical reperti) ------------------------
    ScopeDef("findings:read", "Read + search structured findings + their vocabulary"),
    ScopeDef("findings:write", "Create / update / delete / restore structured findings"),
    ScopeDef(
        "datasets:read",
        "Read training dataset info: build a cohort labels manifest; list the "
        "datasets your studies are in",
    ),
    ScopeDef("datasets:export", "Enqueue a training-cohort byte bundle (ZIP) export job"),
    # --- Pathology / WSI ------------------------------------------------------
    # Whole-slide imaging is a distinct artefact class from DICOM imaging,
    # so it gets its own read scope: an operator can grant a pathology
    # assistant slide access without also exposing the radiology series.
    # Slide ANNOTATIONS (polygons / counts) reuse the shared annotations:*
    # scopes (the Marker layer is one surface across radiology + pathology).
    ScopeDef(
        "pathology:read",
        "Read pathology whole-slide images: metadata, thumbnail, macro, "
        "and region crops (so a vision LLM can look at the tissue)",
    ),
    # --- Imaging --------------------------------------------------------------
    ScopeDef("imaging:read", "Read DICOM series metadata, slices, thumbnails"),
    ScopeDef(
        "imaging:compute",
        "Trigger expensive imaging compute (segmentations, registrations, "
        "embeddings, descriptive analyses)",
    ),
    # --- Tags + metadata ------------------------------------------------------
    ScopeDef("tags:read", "Read tags + tag aliases"),
    ScopeDef("tags:write", "Add / replace / remove tags on study / series / patient"),
    # Descriptive-metadata edits on the imaging hierarchy. Distinct from
    # ``tags:write`` (a tag is a searchable label) and from
    # ``imaging:compute`` (expensive derived-data production): these edit
    # the human-readable ``*_description`` / ``body_part`` display fields.
    # The DICOM-authoritative columns (UIDs, acquired modality) stay
    # read-only at the endpoint. A dedicated scope lets an operator grant
    # a metadata-tidying assistant exactly this, without tag or compute
    # privileges.
    ScopeDef(
        "studies:write_metadata",
        "Edit a study's safe descriptive fields (study_description). "
        "DICOM-authoritative fields stay read-only.",
    ),
    ScopeDef(
        "series:write_metadata",
        "Edit a series' safe descriptive fields (series_description, "
        "body_part_examined, corrected modality). DICOM-authoritative "
        "fields stay read-only.",
    ),
    # --- Folders (Google Drive-style hierarchical grouping) -------------------
    # Folders hold heterogeneous items (study / series / report / annotation /
    # document / consultation / sub-folder). They are the primary navigation
    # surface inside a fascicolo and the agent must be able to read + reshape
    # the tree to reorganise the patient's records. Folder *sharing* (which
    # mints cross-patient grants) stays human-only and lives off the
    # ``synthesis:sign``-style ``request.state.is_agent`` refusal at the
    # backend share endpoint.
    ScopeDef("folders:read", "List folders + read folder contents (items, subfolders)"),
    ScopeDef(
        "folders:write",
        "Create / rename / move / delete folders, add / remove items (reshape the fascicolo tree)",
    ),
    # --- Search ---------------------------------------------------------------
    ScopeDef("search:read", "Full-text + semantic search across visible patients"),
    # --- Q&A orchestrator -----------------------------------------------------
    # ``qna:ask`` is opt-in even when the assistant already holds
    # documents:read + patients:read because invoking the orchestrator
    # spends platform-paid LLM tokens. The operator should grant it
    # explicitly so a leaked agent token cannot drain the wallet.
    ScopeDef(
        "qna:ask",
        "Run the Q&A orchestrator (server-side LLM tool-use loop) for a patient. "
        "Spends platform-paid tokens billed against the user wallet.",
        sensitive=True,
    ),
    # --- Care phases (semantic timeline groupings) ----------------------------
    # Phases are persisted, patient-scoped semantic episodes (diagnosis,
    # surgery, follow-up, surveillance, ...). Read covers timeline /
    # phase / material / revisions; ``propose`` is dry-run-only LLM
    # classification (no DB write); ``write`` covers everything that
    # mutates the persisted phase set or its event assignments.
    ScopeDef("phases:read", "Read care timeline + phases + material + revisions"),
    ScopeDef(
        "phases:propose",
        "Run the LLM classifier to propose a phase partition (dry-run; no DB writes)",
    ),
    ScopeDef(
        "phases:write",
        "Apply / create / update / assign / unassign / reorder / restore care phases",
    ),
    # --- Notifications (outbound reminders, v3.5) ----------------------------
    ScopeDef(
        "notifications:read",
        "Read outbound notification dispatches: scheduled / sent / cancelled / failed.",
    ),
    ScopeDef(
        "notifications:write",
        "Configure per-contact channels + consent, cancel queued dispatches, "
        "send test notifications. Outbound side-effects: emails / webhooks "
        "to third parties; treat as sensitive even though we only target "
        "patient_contacts the operator already owns.",
        sensitive=True,
    ),
    # --- Patient tasks (operational checklist, v3.4) -------------------------
    # Tasks are private operational to-dos attached to a fascicolo
    # (impegnativa, pharmacy run, transport). Distinct from
    # clinical_events because they don't land in the clinical record /
    # FSE export. Two flat scopes mirroring the events:* pattern; no
    # narrower ``tasks:complete`` (the system has no scope hierarchy
    # and a "just spunta done" agent gets ``tasks:write`` whose blast
    # radius is bounded to operational state, not to clinical content).
    ScopeDef("tasks:read", "Read patient tasks (operational checklist) + transitions audit"),
    ScopeDef(
        "tasks:write",
        "Create / update / delete patient tasks + all FSM transitions "
        "(start / snooze / wake / complete / drop / reopen)",
    ),
    # --- Admin maintenance (platform-wide, owner must be admin) ---------------
    # The backend gates these endpoints with
    # ``require_admin_or_scoped_agent``: the assistant's OWNER must be a
    # platform admin AND the operator must have granted this scope. Bounded
    # to non-destructive embedding maintenance (coverage reads + enqueueing
    # idempotent (re)embed jobs); destructive admin surfaces stay
    # structurally human-only behind ``require_admin``. Sensitive because it
    # is platform-wide rather than patient-scoped.
    ScopeDef(
        "admin:embeddings",
        "Read embedding coverage (aggregate counts per model/kind) and enqueue "
        "missing/failed (re)embedding jobs, including per-model text-chunk "
        "re-embeds. Owner must be a platform admin.",
        sensitive=True,
    ),
)


SCOPE_BY_ID: dict[str, ScopeDef] = {s.id: s for s in SCOPE_CATALOG}


GRANTABLE_SCOPES: frozenset[str] = frozenset(s.id for s in SCOPE_CATALOG if not s.human_only)


def is_grantable(scope_id: str) -> bool:
    """True when ``scope_id`` is in the catalogue and may be given to an
    assistant."""
    return scope_id in GRANTABLE_SCOPES


__all__ = ["GRANTABLE_SCOPES", "SCOPE_BY_ID", "SCOPE_CATALOG", "ScopeDef", "is_grantable"]
