"""Which agent permission each MCP tool needs.

The permissions themselves are the backend's catalogue
(``bvphoenix.auth.agent_scopes``); this module only says, per tool,
which one of them a call requires. A tool with no entry is refused
(fail-closed), and ``tests/test_scope_catalogue_agreement.py`` asserts
that every id named here exists in the backend's catalogue and is
grantable.
"""

from __future__ import annotations

# Single-source mapping tool_name → scope_id. Each new MCP tool MUST
# register here; the dispatcher refuses to invoke a tool that has no
# entry (fail-closed).
TOOL_SCOPE: dict[str, str] = {
    # --- discovery / read ---
    "search_patients": "patients:read",
    "search_studies": "imaging:read",
    "search_hybrid": "search:read",
    "semantic_search": "search:read",
    "search_by_tags": "tags:read",
    "list_tags": "tags:read",
    # --- navigation / read ---
    "get_patient": "patients:read",
    "get_fascicolo_index": "patients:read",
    "get_patient_timeline": "patients:read",
    "list_patient_documents": "documents:read",
    "get_study": "imaging:read",
    "get_deidentification_provenance": "imaging:read",
    "get_series": "imaging:read",
    "get_series_dicom_meta": "imaging:read",
    "get_series_thumbnail": "imaging:read",
    "get_series_slice": "imaging:read",
    "get_study_thumbnails": "imaging:read",
    "describe_series": "imaging:read",
    # Pathology / WSI reads
    "list_pathology_slides": "pathology:read",
    "get_pathology_slide": "pathology:read",
    "get_slide_thumbnail": "pathology:read",
    "get_slide_macro": "pathology:read",
    "get_slide_region": "pathology:read",
    "list_reports": "reports:read",
    "get_document_text": "documents:read",
    "get_document_references": "documents:read",
    "find_documents_by_content_hash": "documents:read",
    "download_document_binary": "documents:download",
    "get_fascicolo_bundle": "patients:read",
    "get_lab_timeseries": "patients:read",
    "get_annotations": "annotations:read",
    "get_segmentations": "imaging:read",
    "get_registration": "imaging:read",
    "get_suv": "imaging:read",
    "crop_series_roi": "imaging:read",
    # --- writes ---
    "update_patient": "patients:write",
    "add_patient_contact": "patients:write",
    "remove_patient_contact": "patients:write",
    "decode_codice_fiscale": "patients:read",  # parser, no DB write
    "update_document": "documents:write",
    "bulk_update_documents": "documents:write",
    "delete_document": "documents:delete",
    "restore_document": "documents:delete",
    "merge_documents": "documents:merge",
    "link_document_to_study": "documents:write",  # legacy; v3 successor TBD
    "unlink_document_from_study": "documents:write",
    "write_annotation": "annotations:write",
    "update_annotation": "annotations:write",
    "delete_annotation": "annotations:write",
    "restore_annotation": "annotations:write",
    "get_annotation_revisions": "annotations:read",
    "get_finding_vocab": "findings:read",
    "search_findings": "findings:read",
    "find_similar_findings": "findings:read",
    "get_finding": "findings:read",
    "get_finding_revisions": "findings:read",
    "create_finding": "findings:write",
    "update_finding": "findings:write",
    "delete_finding": "findings:write",
    "restore_finding": "findings:write",
    "add_finding_geometry": "findings:write",
    "promote_finding_measurement": "findings:write",
    "create_findings_from_hot_spots": "findings:write",
    # Lesion tracks — longitudinal follow-up over findings; reads/writes
    # ride the findings scopes (a track is a view over the diagnosis layer).
    "list_lesion_tracks": "findings:read",
    "get_lesion_track": "findings:read",
    "get_lesion_trajectory": "findings:read",
    "get_lesion_track_revisions": "findings:read",
    "create_lesion_track": "findings:write",
    "update_lesion_track": "findings:write",
    "delete_lesion_track": "findings:write",
    "restore_lesion_track": "findings:write",
    "add_finding_to_track": "findings:write",
    "remove_finding_from_track": "findings:write",
    # Propagation triggers an expensive worker but its consequential effect
    # is a medical Finding write, so it is gated on findings:write.
    "propagate_lesion": "findings:write",
    # Response assessments (RECIST roll-up over the findings layer).
    "list_response_assessments": "findings:read",
    "get_response_assessment": "findings:read",
    "get_response_assessment_revisions": "findings:read",
    "compute_response_assessment": "findings:write",
    "recompute_response_assessment": "findings:write",
    "update_response_assessment": "findings:write",
    "delete_response_assessment": "findings:write",
    "restore_response_assessment": "findings:write",
    "export_training_manifest": "datasets:read",
    "export_training_cohort_bundle": "datasets:export",
    "list_my_datasets": "datasets:read",
    "write_clinical_note": "annotations:write",
    "update_clinical_note": "annotations:write",
    "delete_clinical_note": "annotations:write",
    "embed_series": "imaging:compute",
    "register_series": "imaging:compute",
    # Segmentation writes — model-driven mask production. Auto + interactive
    # land under ``imaging:compute`` (they trigger expensive worker passes
    # and the platform pays the inference cost). External mask upload is
    # data-only and rides ``annotations:write`` to match the backend
    # ``WRITE_ANNOTATIONS`` permission used by the upload endpoint.
    "auto_segment_series": "imaging:compute",
    "predict_segmentation_interactive": "imaging:compute",
    "upload_segmentation": "annotations:write",
    "delete_segmentation": "annotations:write",
    "measure_distance": "imaging:read",
    "measure_volume": "imaging:read",
    "find_hot_spots": "imaging:read",
    "compute_roi_stats": "imaging:read",
    # Multiphase contrast-CT acquisition phases. Reading the manifest is a
    # metadata read; running the classifier is a "descriptive analysis"
    # that persists derived labels, so it rides imaging:compute (NOT the
    # care-timeline phases:* scope).
    "list_study_phases": "imaging:read",
    "detect_study_phases": "imaging:compute",
    "set_series_acquisition_phase": "imaging:compute",
    "compute_phase_washout": "imaging:read",
    "compute_washout_map": "imaging:read",
    # Persisted wash-out measurements are a structured imaging finding, so
    # they ride the findings:* scopes (like lesion_tracks / response_assessments).
    "create_phase_enhancement_set": "findings:write",
    "list_phase_enhancement_sets": "findings:read",
    "get_phase_enhancement_set": "findings:read",
    "delete_phase_enhancement_set": "findings:write",
    "restore_phase_enhancement_set": "findings:write",
    "add_tag_to_study": "tags:write",
    "remove_tag_from_study": "tags:write",
    "replace_study_tags": "tags:write",
    "update_series_metadata": "series:write_metadata",
    "update_study_metadata": "studies:write_metadata",
    "summarize": "search:read",
    "extract_document_entities": "reports:write",
    "similar_to": "search:read",
    # --- v3 tool surface (phase 3d) ----------------------------------
    # Discovery + Navigation:
    "find_clinical_events": "events:read",
    "get_event": "events:read",
    "create_clinical_event": "events:write",
    "update_clinical_event": "events:write",
    "delete_clinical_event": "events:write",
    # ClinicalEvent binary attachments — sub-resource of the event, so
    # writes ride ``events:write`` (the agent gets the whole event
    # lifecycle under one scope). Reads ride ``events:read`` and the
    # binary download path is auth-checked + bucket-isolated so the
    # storage_key never leaks to the caller.
    "upload_clinical_event_attachment": "events:write",
    "list_clinical_event_attachments": "events:read",
    "download_clinical_event_attachment": "events:read",
    "delete_clinical_event_attachment": "events:write",
    "promote_clinical_event_attachment": "events:write",
    # Event ↔ curated drive Document links. Linking/unlinking a document
    # to the event is part of the event's surface, so it rides
    # ``events:write``; the list is ``events:read``. The document the
    # link points at is still gated by the patient read/write the
    # backend enforces on top.
    "link_event_document": "events:write",
    "list_event_documents": "events:read",
    "unlink_event_document": "events:write",
    # --- Sharing (sensitive scope; see SCOPE_CATALOG sharing:write) ----
    "create_study_share_link": "sharing:write",
    "create_folder_share_link": "sharing:write",
    "list_share_links": "sharing:write",
    "update_share_link": "sharing:write",
    "revoke_share_link": "sharing:write",
    # --- Fascicolo export + tokenised download --------------------------
    # The four enqueue tools + the download-token mint egress full PHI,
    # so they ride the sensitive ``fascicolo:export`` scope. ``get_job``
    # is a read-only status poll (ownership re-gated server-side, 404 on
    # foreign jobs) and rides the lowest-privilege ``patients:read`` so
    # any session that kicked off an export can watch it finish.
    "export_fascicolo": "fascicolo:export",
    "export_study": "fascicolo:export",
    "export_segmentation_dicom_seg": "fascicolo:export",
    "export_folder": "fascicolo:export",
    "bulk_download": "fascicolo:export",
    "issue_download_token": "fascicolo:export",
    "get_job": "patients:read",
    # Account-wide portable PHR-Bundle (GDPR Art. 20). Its own scope so
    # an operator can grant "give me my data back" without also handing
    # over per-patient DICOM egress.
    "export_health_record_bundle": "health_record:export",
    "get_consent_ledger": "consent:read",
    # --- Calendar transitions (FSM-checked sub-resources) ----------------
    "confirm_event": "events:write",
    "reschedule_event": "events:write",
    "complete_event": "events:write",
    "cancel_event": "events:write",
    "mark_event_missed": "events:write",
    # Not an FSM transition: amend_event_time corrects the RECORDED
    # clinical time of an event without moving its status (the only way
    # to re-date a terminal row). Same blast radius as the transitions
    # above (one audited write on the event row), so it takes the same
    # scope.
    "amend_event_time": "events:write",
    # --- Calendar discovery + feed ---------------------------------------
    "find_upcoming_events": "events:read",
    "find_overdue_events": "events:read",
    "find_events_by_date_range": "events:read",
    "export_calendar_ics": "calendar:read",
    "export_event_ics": "calendar:read",
    "list_calendar_subscriptions": "calendar:read",
    "create_calendar_subscription": "calendar:subscribe",
    "revoke_calendar_subscription": "calendar:subscribe",
    "propose_event_link": "documents:read",
    "confirm_event_link": "reports:write",
    "find_reports": "reports:read",
    "get_report_content": "reports:read",
    "get_provenance_chain": "provenance:read",
    "lookup_external_identifier": "lookup:external",
    # Ingestion:
    "extract_report_content": "reports:write",
    "link_external_identifier": "patients:identify",
    # Synthesis:
    "create_canonical_referto": "synthesis:write",
    "cite_source": "reports:write",
    "endorse_report_content": "reports:endorse",
    "reject_report_content": "synthesis:write",
    "supersede_report_content": "synthesis:write",
    "update_report_content": "reports:write",
    # Document operations:
    "ingest_document": "documents:ingest",
    # Resumable upload sessions (DESIGN.md §11.6) — all under documents:ingest;
    # get_upload_session is read-only but there is no separate upload-read scope.
    "create_upload_session": "documents:ingest",
    "upload_session_chunk": "documents:ingest",
    "get_upload_session": "documents:ingest",
    "commit_upload_session": "documents:ingest",
    "abort_upload_session": "documents:ingest",
    "merge_aliases": "documents:merge",
    "split_alias": "documents:merge",
    "download_source_document": "documents:download",
    # Folders (Google Drive-style hierarchical grouping):
    "list_folders": "folders:read",
    "get_folder": "folders:read",
    "create_folder": "folders:write",
    "update_folder": "folders:write",
    "delete_folder": "folders:write",
    "add_item_to_folder": "folders:write",
    "remove_item_from_folder": "folders:write",
    # Care phases (semantic timeline groupings):
    "get_care_timeline": "phases:read",
    "render_care_timeline_svg": "phases:read",
    "get_care_phase": "phases:read",
    "list_care_phase_material": "phases:read",
    "list_care_phase_revisions": "phases:read",
    "propose_care_phases": "phases:propose",
    "apply_phase_proposal": "phases:write",
    "create_care_phase": "phases:write",
    "update_care_phase": "phases:write",
    "assign_event_to_phase": "phases:write",
    "unassign_event_from_phase": "phases:write",
    "reorder_care_phases": "phases:write",
    "restore_care_phase_revision": "phases:write",
    "list_care_phases": "phases:read",
    "get_care_timeline_health": "phases:read",
    "delete_care_phase": "phases:write",
    "export_care_timeline_ics": "phases:read",
    "export_care_timeline_pdf": "phases:read",
    # Caller introspection: scope-free (any authenticated session can
    # ask "what scopes do I hold?"). Mapped to ``patients:read`` as
    # the lowest-privilege scope we already require for any session.
    "get_my_scopes": "patients:read",
    # Inline documentation: returns purely static Markdown guides
    # (mention DSL, agent-writes contract, scopes overview). No PHI,
    # no runtime state. Mapped to ``patients:read`` for the same
    # reason as ``get_my_scopes``: every authenticated session holds
    # it, and the tool must be discoverable / invokable regardless
    # of which write scopes the assistant carries.
    "help": "patients:read",
    # --- Q&A orchestrator (M6 of the patient Q&A plan) -------------
    # The high-level tool runs the server-side agent loop and is
    # billed against the user wallet; the read-only chunk search is
    # mapped to documents:read since it returns excerpts of patient
    # content the assistant already holds the right to read.
    "ask_about_patient": "qna:ask",
    "search_text_chunks": "documents:read",
    # Notifications (v3.5)
    "list_notification_dispatches": "notifications:read",
    "cancel_pending_dispatch": "notifications:write",
    "configure_contact_channel": "notifications:write",
    "revoke_consent": "notifications:write",
    "send_test_notification": "notifications:write",
    "start_telegram_link": "notifications:write",
    "check_telegram_link": "notifications:read",
    "unlink_telegram": "notifications:write",
    # Patient tasks (v3.4 — operational checklist alongside clinical events):
    "list_patient_tasks": "tasks:read",
    "get_patient_task": "tasks:read",
    "find_overdue_tasks": "tasks:read",
    "find_tasks_due_today": "tasks:read",
    "create_patient_task": "tasks:write",
    "update_patient_task": "tasks:write",
    "delete_patient_task": "tasks:write",
    "restore_patient_task": "tasks:write",
    "start_task": "tasks:write",
    "snooze_task": "tasks:write",
    "wake_task": "tasks:write",
    "complete_task": "tasks:write",
    "drop_task": "tasks:write",
    "reopen_task": "tasks:write",
    "assign_task_to_contact": "tasks:write",
    # Calendar export per single task — read-only, so the more lenient
    # tasks:read scope (NOT calendar:read) so an assistant with only
    # the task-checklist scope can still hand the user a downloadable
    # invite. Mirrors export_event_ics but rides ``tasks:read`` rather
    # than ``calendar:read`` because tasks are not on the calendar feed.
    "export_task_ics": "tasks:read",
    # --- Embeddings admin (MCP-GUI parity for /admin/embeddings) -------
    # All five ride the single admin:embeddings scope: the surface is
    # one capability (embedding maintenance) and the backend re-gates
    # every call on the owner being a platform admin.
    "get_embedding_coverage": "admin:embeddings",
    "get_text_embedding_coverage": "admin:embeddings",
    "retry_failed_embeddings": "admin:embeddings",
    "embed_missing_targets": "admin:embeddings",
    "reembed_text_chunks": "admin:embeddings",
    # --- Patient inbound inbox (fbbf5270 §12) ------------------------
    "list_inbox_items": "inbox:read",
    "get_inbox_item": "inbox:read",
    "list_patient_inbox_addresses": "inbox:manage",
    "create_inbox_address": "inbox:manage",
    "set_inbox_address_label": "inbox:manage",
    "revoke_inbox_address": "inbox:manage",
    "configure_trusted_senders": "inbox:manage",
    "accept_inbox_item": "inbox:review",
    "reject_inbox_item": "inbox:review",
    # --- Public contributions (OpenData publish quarantine) ----------
    "list_contribution_queue": "contributions:read",
    "get_contribution": "contributions:read",
    "get_contribution_gt_boxes": "contributions:label",
    "save_contribution_gt_boxes": "contributions:label",
    "score_contribution_gt": "contributions:label",
    "get_deid_recall_runs": "contributions:read",
    # --- Public dataset catalog (OpenData commons, read-only) --------
    "list_public_datasets": "catalog:read",
    "get_public_dataset": "catalog:read",
    "get_dataset_citation": "catalog:read",
}


def scope_for_tool(tool_name: str) -> str | None:
    """Return the scope id required to invoke the tool, or None if the
    tool is not in the catalog (which the dispatcher treats as a
    fail-closed condition: unknown tool = unauthorised)."""
    return TOOL_SCOPE.get(tool_name)


__all__ = ["TOOL_SCOPE", "scope_for_tool"]
