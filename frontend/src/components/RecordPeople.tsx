"use client";

import { useTranslations } from "next-intl";
import Link from "next/link";

import LineIcon from "@/components/icons/LineIcon";
import type { Patient } from "@/lib/api";
import { initials } from "@/lib/initials";

const SHOWN = 4;

/**
 * One line under the patient's name: who can open this record. It answers
 * the question at a glance and leads to the tab where it can be changed;
 * the full cards used to sit here and pushed the documents off the screen.
 */
export default function RecordPeople({ patient }: { patient: Patient }) {
  const t = useTranslations("patient");
  const people = (patient.contacts ?? []).filter((c) => c.delegation_share_link_id);
  if (people.length === 0) return null;
  const shown = people.slice(0, SHOWN);
  return (
    <Link href={`/patients/${patient.id}?view=shares`} className="record-people" scroll={false}>
      <span className="record-people__faces" aria-hidden>
        {shown.map((c) => (
          <span key={c.id ?? c.label} className="avatar avatar--sm">
            {initials(c.label)}
          </span>
        ))}
      </span>
      <span>
        {t("peopleLine", {
          names: shown.map((c) => c.label).join(", "),
          more: people.length - shown.length,
        })}
      </span>
      <LineIcon name="lock" size={14} />
    </Link>
  );
}
