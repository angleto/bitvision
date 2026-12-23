"use client";

// Trigger affordance for the folder-share variant of SendStudyDialog.
// Twin of SendStudyButton: 22x22 icon for card-foot toolbars, plus a
// labelled inline button for headers. Reuses SendStudyDialog directly
// — the dialog accepts a ``kind`` prop that re-routes the share-create
// call to ``foldersApi.shareLink`` while keeping the form, recipient
// autocomplete, expiry/password/label flow, delivery toggle, and
// post-success panel identical.

import { useTranslations } from "next-intl";
import { useState } from "react";

import SendStudyDialog from "@/components/SendStudyDialog";
import SendIcon from "@/components/icons/SendIcon";

interface Props {
  folderId: string;
  patientId: string;
  folderLabel?: string | null;
  variant?: "icon" | "button";
  stopPropagation?: boolean;
}

export default function SendFolderButton({
  folderId,
  patientId,
  folderLabel,
  variant = "icon",
  stopPropagation = true,
}: Props) {
  const t = useTranslations("sendStudy");
  const [open, setOpen] = useState(false);

  if (variant === "icon") {
    return (
      <>
        <button
          type="button"
          onClick={(e) => {
            if (stopPropagation) e.stopPropagation();
            setOpen(true);
          }}
          title={t("titleFolder")}
          aria-label={t("titleFolder")}
          className="icon-btn"
        >
          <SendIcon size={18} />
        </button>
        <SendStudyDialog
          kind="folder"
          studyId={folderId}
          patientId={patientId}
          studyLabel={folderLabel}
          open={open}
          onClose={() => setOpen(false)}
        />
      </>
    );
  }

  return (
    <>
      <button
        type="button"
        className="ghost"
        onClick={(e) => {
          if (stopPropagation) e.stopPropagation();
          setOpen(true);
        }}
      >
        {t("titleFolder")}
      </button>
      <SendStudyDialog
        kind="folder"
        studyId={folderId}
        patientId={patientId}
        studyLabel={folderLabel}
        open={open}
        onClose={() => setOpen(false)}
      />
    </>
  );
}
