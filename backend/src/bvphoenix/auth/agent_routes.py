"""The routes an AI assistant may call, and the permission each one needs.

An assistant's credential resolves to its owner's account, so without
this map every route that accepts the owner would also accept the
assistant, with the owner's rights: measured on 2026-12-19, 450 of 497
routes had no assistant check, and an assistant granted only
``patients:read`` could enrol a second factor on its owner's account,
change its own permissions and mint public share links. The map turns
that around: ``auth.deps`` checks it once, at the door every assistant
comes in through, and a route with no entry here is refused to every
assistant whatever it holds (403 ``assistant_route_not_open``).

Not in the map on purpose: what spans the owner's whole account rather
than the patients granted to the assistant (the GDPR export of every
patient, the consent ledger of the account), because an assistant is
always bound to a set of patients.

An entry names one or more scopes of ``auth.agent_scopes``; holding any
one of them admits the call (a route read by tools of two families, such
as a clinical event read both by the event tools and by the care-phase
tools, names both). An entry with no scope is open to any confirmed
assistant: only routes that tell the assistant about itself or record
its own activity.

The map admits a call, it does not authorise it on the data. Which
patients an assistant reaches is narrowed in ``services.permissions``,
and a route may still require a further scope for part of its input
(``PATCH /api/patients/{patient_id}`` asks ``patients:identify`` for
identifier changes).

How the entries were collected, on 2026-12-19: every MCP tool was run
against a recording transport with variants of its arguments (229
routes), the MCP sources were read for backend paths the runs did not
reach (6 more), and every route that already declared an agent scope
kept it (20). ``mcp/tests/test_agent_route_map.py`` replays the tools
and fails when a tool calls a route this map does not open to the
tool's scope. What it does not cover: a backend call the replay does
not reach because it depends on a response the recording transport does
not give; ``tests/test_agent_route_map.py`` lists the tools for which
that is known.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

# (method, path template as FastAPI registers it, scopes any one of which admits the call)
AGENT_ROUTE_ENTRIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # --- api.audit ---
    ("POST", "/api/audit/mcp", ()),
    # --- api.auth ---
    ("POST", "/api/auth/download-token", ("fascicolo:export",)),
    # --- api.calendar ---
    ("GET", "/api/clinical-events/{event_id}/calendar.ics", ("calendar:read",)),
    ("GET", "/api/patient-tasks/{task_id}/calendar.ics", ("tasks:read",)),
    ("GET", "/api/patients/{patient_id}/calendar", ("calendar:read", "events:read")),
    ("GET", "/api/patients/{patient_id}/calendar/subscriptions", ("calendar:read",)),
    ("POST", "/api/patients/{patient_id}/calendar/subscriptions", ("calendar:subscribe",)),
    (
        "DELETE",
        "/api/patients/{patient_id}/calendar/subscriptions/{subscription_id}",
        ("calendar:subscribe",),
    ),
    # --- api.care_phases ---
    ("GET", "/api/patients/{patient_id}/care-phases", ("phases:read", "phases:write")),
    ("POST", "/api/patients/{patient_id}/care-phases", ("phases:write",)),
    ("DELETE", "/api/patients/{patient_id}/care-phases/{phase_id}", ("phases:write",)),
    ("GET", "/api/patients/{patient_id}/care-phases/{phase_id}", ("phases:read",)),
    ("PATCH", "/api/patients/{patient_id}/care-phases/{phase_id}", ("phases:write",)),
    (
        "DELETE",
        "/api/patients/{patient_id}/care-phases/{phase_id}/events/{event_id}",
        ("phases:write",),
    ),
    (
        "PUT",
        "/api/patients/{patient_id}/care-phases/{phase_id}/events/{event_id}",
        ("phases:write",),
    ),
    ("GET", "/api/patients/{patient_id}/care-phases/{phase_id}/material", ("phases:read",)),
    ("POST", "/api/patients/{patient_id}/care-phases/{phase_id}/restore", ("phases:write",)),
    ("GET", "/api/patients/{patient_id}/care-phases/{phase_id}/revisions", ("phases:read",)),
    ("POST", "/api/patients/{patient_id}/care-phases:apply-proposal", ("phases:write",)),
    ("POST", "/api/patients/{patient_id}/care-phases:propose", ("phases:propose",)),
    ("POST", "/api/patients/{patient_id}/care-phases:reorder", ("phases:write",)),
    ("GET", "/api/patients/{patient_id}/care-timeline", ("phases:read",)),
    ("GET", "/api/patients/{patient_id}/care-timeline/health", ("phases:read",)),
    # --- api.clinical_event_attachments ---
    ("GET", "/api/clinical-events/{event_id}/attachments", ("events:read",)),
    ("POST", "/api/clinical-events/{event_id}/attachments", ("events:write",)),
    ("DELETE", "/api/clinical-events/{event_id}/attachments/{att_id}", ("events:write",)),
    ("GET", "/api/clinical-events/{event_id}/attachments/{att_id}/download", ("events:read",)),
    (
        "POST",
        "/api/clinical-events/{event_id}/attachments/{att_id}/promote-to-document",
        ("events:write",),
    ),
    ("GET", "/api/clinical-events/{event_id}/documents", ("events:read",)),
    ("POST", "/api/clinical-events/{event_id}/documents", ("events:write",)),
    ("DELETE", "/api/clinical-events/{event_id}/documents/{link_id}", ("events:write",)),
    # --- api.clinical_events ---
    ("POST", "/api/clinical-events", ("events:write",)),
    ("DELETE", "/api/clinical-events/{event_id}", ("events:write",)),
    ("GET", "/api/clinical-events/{event_id}", ("events:read", "phases:write")),
    ("PATCH", "/api/clinical-events/{event_id}", ("events:write",)),
    ("POST", "/api/clinical-events/{event_id}/amend-time", ("events:write",)),
    ("POST", "/api/clinical-events/{event_id}/cancel", ("events:write",)),
    ("POST", "/api/clinical-events/{event_id}/complete", ("events:write",)),
    ("POST", "/api/clinical-events/{event_id}/confirm", ("events:write",)),
    ("POST", "/api/clinical-events/{event_id}/mark-missed", ("events:write",)),
    ("POST", "/api/clinical-events/{event_id}/reschedule", ("events:write",)),
    ("GET", "/api/documents/{document_id}/propose-events", ("documents:read",)),
    ("GET", "/api/patients/{patient_id}/clinical-events", ("events:read",)),
    # --- api.clinical_notes ---
    ("GET", "/api/patients/{patient_id}/notes", ("annotations:read",)),
    ("POST", "/api/patients/{patient_id}/notes", ("annotations:write",)),
    ("DELETE", "/api/patients/{patient_id}/notes/{note_id}", ("annotations:write",)),
    ("PATCH", "/api/patients/{patient_id}/notes/{note_id}", ("annotations:write",)),
    # --- api.dicomweb ---
    ("GET", "/api/dicom/instances", ("imaging:read",)),
    ("GET", "/api/dicom/series", ("imaging:read",)),
    ("GET", "/api/dicom/studies", ("imaging:read",)),
    ("GET", "/api/dicom/studies/{study_uid}", ("imaging:read",)),
    ("GET", "/api/dicom/studies/{study_uid}/instances", ("imaging:read",)),
    ("GET", "/api/dicom/studies/{study_uid}/metadata", ("imaging:read",)),
    ("GET", "/api/dicom/studies/{study_uid}/series", ("imaging:read",)),
    ("GET", "/api/dicom/studies/{study_uid}/series/{series_uid}", ("imaging:read",)),
    ("GET", "/api/dicom/studies/{study_uid}/series/{series_uid}/instances", ("imaging:read",)),
    (
        "GET",
        "/api/dicom/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}",
        ("imaging:read",),
    ),
    (
        "GET",
        "/api/dicom/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}/bulkdata/{tag}",
        ("imaging:read",),
    ),
    (
        "GET",
        "/api/dicom/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}/frames/{frame_list}",
        ("imaging:read",),
    ),
    (
        "GET",
        "/api/dicom/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}/metadata",
        ("imaging:read",),
    ),
    ("GET", "/api/dicom/studies/{study_uid}/series/{series_uid}/metadata", ("imaging:read",)),
    # --- api.documents ---
    ("POST", "/api/documents/ingest", ("documents:ingest",)),
    ("POST", "/api/documents/merge", ("documents:merge",)),
    ("GET", "/api/documents/{document_id}/download", ("documents:download",)),
    ("POST", "/api/documents/{document_id}/split", ("documents:merge",)),
    # --- api.embeddings_admin ---
    ("GET", "/api/embeddings/coverage", ("admin:embeddings",)),
    ("POST", "/api/embeddings/embed-missing", ("admin:embeddings",)),
    ("POST", "/api/embeddings/retry-failed", ("admin:embeddings",)),
    ("GET", "/api/embeddings/text-chunks/coverage", ("admin:embeddings",)),
    ("POST", "/api/embeddings/text-chunks/embed-missing", ("admin:embeddings",)),
    # --- api.external_identifiers ---
    ("GET", "/api/patients/lookup-external", ("lookup:external",)),
    ("POST", "/api/patients/{patient_id}/external-identifiers", ("patients:identify",)),
    # --- api.findings ---
    ("GET", "/api/findings/search", ("findings:read",)),
    ("GET", "/api/findings/vocab", ("findings:read",)),
    ("DELETE", "/api/findings/{finding_id}", ("findings:write",)),
    ("GET", "/api/findings/{finding_id}", ("findings:read",)),
    ("PATCH", "/api/findings/{finding_id}", ("findings:write",)),
    ("POST", "/api/findings/{finding_id}/geometry", ("findings:write",)),
    ("POST", "/api/findings/{finding_id}/promote-measurement", ("findings:write",)),
    ("POST", "/api/findings/{finding_id}/restore", ("findings:write",)),
    ("GET", "/api/findings/{finding_id}/revisions", ("findings:read",)),
    ("GET", "/api/findings/{finding_id}/similar", ("findings:read",)),
    ("GET", "/api/patients/{patient_id}/findings", ("findings:read",)),
    ("POST", "/api/patients/{patient_id}/findings", ("findings:write",)),
    ("POST", "/api/series/{series_id}/findings-from-hot-spots", ("findings:write",)),
    # --- api.folders ---
    ("GET", "/api/folders", ("folders:read",)),
    ("POST", "/api/folders", ("folders:write",)),
    ("DELETE", "/api/folders/{folder_id}", ("folders:write",)),
    ("GET", "/api/folders/{folder_id}", ("folders:read",)),
    ("PATCH", "/api/folders/{folder_id}", ("folders:write",)),
    ("POST", "/api/folders/{folder_id}/items", ("folders:write",)),
    ("DELETE", "/api/folders/{folder_id}/items/{resource_kind}/{resource_id}", ("folders:write",)),
    # --- api.inbox ---
    ("GET", "/api/patients/{patient_id}/inbox/addresses", ("inbox:manage",)),
    ("POST", "/api/patients/{patient_id}/inbox/addresses", ("inbox:manage",)),
    ("PATCH", "/api/patients/{patient_id}/inbox/addresses/{address_id}", ("inbox:manage",)),
    ("POST", "/api/patients/{patient_id}/inbox/addresses/{address_id}/revoke", ("inbox:manage",)),
    ("GET", "/api/patients/{patient_id}/inbox/items", ("inbox:read",)),
    ("GET", "/api/patients/{patient_id}/inbox/items/{item_id}", ("inbox:read",)),
    ("POST", "/api/patients/{patient_id}/inbox/items/{item_id}/accept", ("inbox:review",)),
    ("POST", "/api/patients/{patient_id}/inbox/items/{item_id}/reject", ("inbox:review",)),
    ("GET", "/api/patients/{patient_id}/inbox/trusted-senders", ("inbox:manage",)),
    ("POST", "/api/patients/{patient_id}/inbox/trusted-senders", ("inbox:manage",)),
    ("DELETE", "/api/patients/{patient_id}/inbox/trusted-senders/{entry_id}", ("inbox:manage",)),
    # --- api.jobs ---
    ("GET", "/api/jobs/{job_id}", ("patients:read",)),
    # --- api.lesion_tracks ---
    ("DELETE", "/api/lesion-tracks/{track_id}", ("findings:write",)),
    ("GET", "/api/lesion-tracks/{track_id}", ("findings:read",)),
    ("PATCH", "/api/lesion-tracks/{track_id}", ("findings:write",)),
    ("POST", "/api/lesion-tracks/{track_id}/points", ("findings:write",)),
    ("DELETE", "/api/lesion-tracks/{track_id}/points/{point_id}", ("findings:write",)),
    ("POST", "/api/lesion-tracks/{track_id}/propagate", ("findings:write",)),
    ("POST", "/api/lesion-tracks/{track_id}/restore", ("findings:write",)),
    ("GET", "/api/lesion-tracks/{track_id}/revisions", ("findings:read",)),
    ("GET", "/api/lesion-tracks/{track_id}/trajectory", ("findings:read",)),
    ("GET", "/api/patients/{patient_id}/lesion-tracks", ("findings:read",)),
    ("POST", "/api/patients/{patient_id}/lesion-tracks", ("findings:write",)),
    # --- api.markers ---
    ("DELETE", "/api/markers/{marker_id}", ("annotations:write",)),
    ("PATCH", "/api/markers/{marker_id}", ("annotations:write",)),
    ("POST", "/api/markers/{marker_id}/restore", ("annotations:write",)),
    ("GET", "/api/markers/{marker_id}/revisions", ("annotations:read",)),
    ("GET", "/api/patients/{patient_id}/markers", ("annotations:read",)),
    ("POST", "/api/patients/{patient_id}/markers", ("annotations:write",)),
    # --- api.me ---
    ("GET", "/api/me/scopes", ()),
    # --- api.notifications ---
    ("POST", "/api/notification-dispatches/{dispatch_id}/cancel", ("notifications:write",)),
    (
        "POST",
        "/api/patients/{patient_id}/contacts/{contact_id}/configure-channel",
        ("notifications:write",),
    ),
    (
        "POST",
        "/api/patients/{patient_id}/contacts/{contact_id}/revoke-consent",
        ("notifications:write",),
    ),
    (
        "POST",
        "/api/patients/{patient_id}/contacts/{contact_id}/telegram-link/start",
        ("notifications:write",),
    ),
    (
        "GET",
        "/api/patients/{patient_id}/contacts/{contact_id}/telegram-link/status",
        ("notifications:read",),
    ),
    (
        "POST",
        "/api/patients/{patient_id}/contacts/{contact_id}/telegram-link/unlink",
        ("notifications:write",),
    ),
    ("GET", "/api/patients/{patient_id}/notification-dispatches", ("notifications:read",)),
    ("POST", "/api/patients/{patient_id}/notifications/test", ("notifications:write",)),
    # --- api.pathology ---
    ("GET", "/api/pathology-slides", ("pathology:read",)),
    ("GET", "/api/pathology-slides/{slide_id}", ("pathology:read",)),
    ("GET", "/api/pathology-slides/{slide_id}/macro", ("pathology:read",)),
    ("GET", "/api/pathology-slides/{slide_id}/region", ("pathology:read",)),
    ("GET", "/api/pathology-slides/{slide_id}/thumbnail", ("pathology:read",)),
    # --- api.patient_export ---
    ("POST", "/api/bulk/download", ("fascicolo:export",)),
    ("POST", "/api/folders/{folder_id}/export", ("fascicolo:export",)),
    ("POST", "/api/patients/{patient_id}/export", ("fascicolo:export",)),
    ("POST", "/api/studies/{study_id}/export", ("fascicolo:export",)),
    # --- api.patient_tasks ---
    ("POST", "/api/patient-tasks", ("tasks:write",)),
    ("DELETE", "/api/patient-tasks/{task_id}", ("tasks:write",)),
    ("GET", "/api/patient-tasks/{task_id}", ("tasks:read",)),
    ("PATCH", "/api/patient-tasks/{task_id}", ("tasks:write",)),
    ("POST", "/api/patient-tasks/{task_id}/complete", ("tasks:write",)),
    ("POST", "/api/patient-tasks/{task_id}/drop", ("tasks:write",)),
    ("POST", "/api/patient-tasks/{task_id}/reopen", ("tasks:write",)),
    ("POST", "/api/patient-tasks/{task_id}/restore", ("tasks:write",)),
    ("POST", "/api/patient-tasks/{task_id}/snooze", ("tasks:write",)),
    ("POST", "/api/patient-tasks/{task_id}/start", ("tasks:write",)),
    ("POST", "/api/patient-tasks/{task_id}/wake", ("tasks:write",)),
    ("GET", "/api/patients/{patient_id}/tasks", ("tasks:read",)),
    # --- api.patients.contacts ---
    ("POST", "/api/patients/{patient_id}/contacts", ("patients:write",)),
    ("DELETE", "/api/patients/{patient_id}/contacts/{contact_id}", ("patients:write",)),
    ("PATCH", "/api/patients/{patient_id}/contacts/{contact_id}", ("patients:write",)),
    # --- api.patients.core ---
    ("GET", "/api/patients", ("patients:read",)),
    ("GET", "/api/patients/{patient_id}", ("patients:read",)),
    ("PATCH", "/api/patients/{patient_id}", ("patients:write",)),
    # --- api.patients.documents ---
    ("GET", "/api/patients/{patient_id}/documents", ("documents:read", "patients:read")),
    ("GET", "/api/patients/{patient_id}/documents-by-hash", ("documents:read",)),
    ("POST", "/api/patients/{patient_id}/documents/bulk_update", ("documents:write",)),
    ("DELETE", "/api/patients/{patient_id}/documents/{doc_id}", ("documents:delete",)),
    ("PATCH", "/api/patients/{patient_id}/documents/{doc_id}", ("documents:write",)),
    ("GET", "/api/patients/{patient_id}/documents/{doc_id}/binary", ("documents:download",)),
    ("GET", "/api/patients/{patient_id}/documents/{doc_id}/binary_url", ("documents:download",)),
    ("GET", "/api/patients/{patient_id}/documents/{doc_id}/entities", ("reports:write",)),
    ("POST", "/api/patients/{patient_id}/documents/{doc_id}/entities", ("reports:write",)),
    ("POST", "/api/patients/{patient_id}/documents/{doc_id}/links", ("documents:write",)),
    (
        "DELETE",
        "/api/patients/{patient_id}/documents/{doc_id}/links/{study_id}/{link_kind}",
        ("documents:write",),
    ),
    ("GET", "/api/patients/{patient_id}/documents/{doc_id}/references", ("documents:read",)),
    ("POST", "/api/patients/{patient_id}/documents/{doc_id}/restore", ("documents:delete",)),
    ("GET", "/api/patients/{patient_id}/documents/{doc_id}/text", ("documents:read",)),
    ("POST", "/api/patients/{patient_id}/documents/{doc_id}/text", ("documents:read",)),
    ("POST", "/api/patients/{patient_id}/documents/{primary_id}/merge", ("documents:merge",)),
    ("GET", "/api/patients/{patient_id}/labs", ("patients:read",)),
    # --- api.patients.fascicolo ---
    ("GET", "/api/patients/{patient_id}/index", ("patients:read",)),
    ("GET", "/api/patients/{patient_id}/timeline", ("patients:read",)),
    # --- api.payouts ---
    ("GET", "/api/me/datasets", ("datasets:read",)),
    # --- api.provenance ---
    ("GET", "/api/provenance/{target_kind}/{target_id}", ("provenance:read",)),
    # --- api.report_contents ---
    ("GET", "/api/clinical-events/{event_id}/report-contents", ("reports:read",)),
    ("POST", "/api/report-contents", ("reports:write", "synthesis:write")),
    ("GET", "/api/report-contents/{rc_id}", ("reports:read",)),
    ("PATCH", "/api/report-contents/{rc_id}", ("reports:write",)),
    ("POST", "/api/report-contents/{rc_id}/cite", ("reports:write",)),
    ("POST", "/api/report-contents/{rc_id}/endorse", ("reports:endorse",)),
    ("POST", "/api/report-contents/{rc_id}/link-document", ("reports:write",)),
    ("POST", "/api/report-contents/{rc_id}/reject", ("synthesis:write",)),
    ("POST", "/api/report-contents/{rc_id}/supersede", ("synthesis:write",)),
    # --- api.response_assessments ---
    ("GET", "/api/patients/{patient_id}/response-assessments", ("findings:read",)),
    ("POST", "/api/patients/{patient_id}/response-assessments", ("findings:write",)),
    ("DELETE", "/api/response-assessments/{ra_id}", ("findings:write",)),
    ("GET", "/api/response-assessments/{ra_id}", ("findings:read",)),
    ("PATCH", "/api/response-assessments/{ra_id}", ("findings:write",)),
    ("POST", "/api/response-assessments/{ra_id}/recompute", ("findings:write",)),
    ("POST", "/api/response-assessments/{ra_id}/restore", ("findings:write",)),
    ("GET", "/api/response-assessments/{ra_id}/revisions", ("findings:read",)),
    # --- api.search ---
    ("GET", "/api/search", ("imaging:read", "tags:read")),
    ("GET", "/api/similar-to/{target_id}", ("search:read",)),
    # --- api.search_hybrid ---
    ("GET", "/api/search/hybrid", ("search:read",)),
    # --- api.search_semantic ---
    ("GET", "/api/search/semantic", ("search:read",)),
    # --- api.segmentations ---
    ("GET", "/api/series/{series_id}/segmentations", ("imaging:read",)),
    ("POST", "/api/series/{series_id}/segmentations", ("annotations:write",)),
    ("POST", "/api/series/{series_id}/segmentations/auto", ("imaging:compute",)),
    ("POST", "/api/series/{series_id}/segmentations/interactive/predict", ("imaging:compute",)),
    ("DELETE", "/api/series/{series_id}/segmentations/{label}", ("annotations:write",)),
    (
        "POST",
        "/api/series/{series_id}/segmentations/{label}/dicom-seg/export",
        ("fascicolo:export",),
    ),
    # --- api.sharing ---
    ("POST", "/api/folders/{folder_id}/share-link", ("sharing:write",)),
    ("GET", "/api/share-links", ("sharing:write",)),
    ("DELETE", "/api/share-links/{link_id}", ("sharing:write",)),
    ("PATCH", "/api/share-links/{link_id}", ("sharing:write",)),
    ("POST", "/api/studies/{study_id}/share", ("sharing:write",)),
    ("GET", "/api/studies/{study_id}/shares", ("sharing:write",)),
    # --- api.studies.bulk ---
    ("POST", "/api/series/{series_id}/hot-spots", ("imaging:read",)),
    # --- api.studies.core ---
    ("GET", "/api/instances/{instance_id}/file", ("imaging:read",)),
    ("GET", "/api/series/{series_id}", ("imaging:read",)),
    ("POST", "/api/series/{series_id}/embed", ("imaging:compute",)),
    ("GET", "/api/series/{series_id}/thumbnail", ("imaging:read",)),
    ("GET", "/api/series/{series_id}/volume-preview.raw", ("imaging:read",)),
    ("GET", "/api/series/{series_id}/volume.raw", ("imaging:read",)),
    ("GET", "/api/studies/{study_id}", ("imaging:read",)),
    ("GET", "/api/studies/{study_id}/deidentification-provenance", ("imaging:read",)),
    # --- api.studies.metadata ---
    ("PATCH", "/api/series/{series_id}", ("series:write_metadata",)),
    ("GET", "/api/series/{series_id}/slice/{idx}", ("imaging:read",)),
    ("PATCH", "/api/studies/{study_id}", ("studies:write_metadata",)),
    # --- api.studies.pet ---
    ("POST", "/api/series/{series_id}/measure/distance", ("imaging:read",)),
    ("POST", "/api/series/{series_id}/measure/volume", ("imaging:read",)),
    ("GET", "/api/series/{series_id}/suv", ("imaging:read",)),
    # --- api.studies.phase_sets ---
    ("DELETE", "/api/phase-enhancement-sets/{set_id}", ("findings:write",)),
    ("GET", "/api/phase-enhancement-sets/{set_id}", ("findings:read",)),
    ("POST", "/api/phase-enhancement-sets/{set_id}/restore", ("findings:write",)),
    ("GET", "/api/studies/{study_id}/phase-enhancement-sets", ("findings:read",)),
    ("POST", "/api/studies/{study_id}/phase-enhancement-sets", ("findings:write",)),
    # --- api.studies.phases ---
    ("PATCH", "/api/series/{series_id}/acquisition-phase", ("imaging:compute",)),
    ("POST", "/api/studies/{study_id}/phase-roi-stats", ("imaging:read",)),
    ("GET", "/api/studies/{study_id}/phases", ("imaging:read",)),
    ("POST", "/api/studies/{study_id}/phases/detect", ("imaging:compute",)),
    ("POST", "/api/studies/{study_id}/washout-map", ("imaging:read",)),
    # --- api.studies.registrations ---
    ("POST", "/api/registrations", ("imaging:compute",)),
    ("GET", "/api/registrations/{registration_id}", ("imaging:read",)),
    # --- api.studies.roi_stats ---
    ("POST", "/api/series/{series_id}/roi-stats", ("imaging:read",)),
    # --- api.studies.segmentations ---
    ("POST", "/api/series/{series_id}/crop", ("imaging:read",)),
    ("GET", "/api/series/{series_id}/dicom_meta", ("imaging:read",)),
    # --- api.summaries ---
    ("POST", "/api/summaries/generate", ("search:read",)),
    # --- api.tags ---
    ("PATCH", "/api/studies/{study_id}/tags", ("tags:write",)),
    ("GET", "/api/tags", ("tags:read",)),
    ("POST", "/api/tags", ("tags:write",)),
    ("POST", "/api/tags/autotag/{target_kind}/{target_id}", ("tags:write",)),
    ("DELETE", "/api/tags/{tag_id}", ("tags:write",)),
    # --- api.training_exports ---
    ("POST", "/api/training-exports", ("datasets:export",)),
    ("POST", "/api/training-exports/manifest", ("datasets:read",)),
    # --- api.upload_sessions ---
    ("POST", "/api/upload/sessions", ("documents:ingest",)),
    ("DELETE", "/api/upload/sessions/{session_id}", ("documents:ingest",)),
    ("GET", "/api/upload/sessions/{session_id}", ("documents:ingest",)),
    ("POST", "/api/upload/sessions/{session_id}/commit", ("documents:ingest",)),
    ("PATCH", "/api/upload/sessions/{session_id}/files/{file_index}", ("documents:ingest",)),
)

AGENT_ROUTES: Mapping[tuple[str, str], frozenset[str]] = MappingProxyType(
    {(method, path): frozenset(scopes) for method, path, scopes in AGENT_ROUTE_ENTRIES}
)


def scopes_for_route(method: str, path: str) -> frozenset[str] | None:
    """The scopes that admit an assistant on this route; ``None`` when
    the route is not open to assistants at all."""
    return AGENT_ROUTES.get((method, path))
