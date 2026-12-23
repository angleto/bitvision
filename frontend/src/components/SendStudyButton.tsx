"use client";

// Trigger affordance for SendStudyDialog. Two visual variants mirror
// StudyExportButton: a 22x22 icon for card-foot toolbars and a
// labelled inline button for the detail-page header.

import { useTranslations } from "next-intl";
import { useState } from "react";

import SendStudyDialog from "@/components/SendStudyDialog";
import SendIcon from "@/components/icons/SendIcon";

interface Props {
  studyId: string;
  patientId: string | null;
  studyLabel?: string | null;
  variant?: "icon" | "button";
  /** Stop the click event from bubbling up to a parent that owns
   *  selection / navigation (study card grid). */
  stopPropagation?: boolean;
}

export default function SendStudyButton({
  studyId,
  patientId,
  studyLabel,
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
          title={t("title")}
          aria-label={t("title")}
          className="icon-btn"
        >
          <SendIcon size={18} />
        </button>
        <SendStudyDialog
          studyId={studyId}
          patientId={patientId}
          studyLabel={studyLabel}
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
        {t("title")}
      </button>
      <SendStudyDialog
        studyId={studyId}
        patientId={patientId}
        studyLabel={studyLabel}
        open={open}
        onClose={() => setOpen(false)}
      />
    </>
  );
}
