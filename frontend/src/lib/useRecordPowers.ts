"use client";

import { useEffect, useState } from "react";

import { patientsApi } from "@/lib/api";
import { NO_POWERS, type RecordPowers, recordPowers } from "@/lib/recordPowers";

/**
 * Powers on a record the page has not loaded itself: ``null`` until the
 * server has answered, and none if it does not.
 */
export function useRecordPowers(patientId: string | null | undefined): RecordPowers | null {
  const [powers, setPowers] = useState<RecordPowers | null>(null);
  useEffect(() => {
    setPowers(null);
    if (!patientId) return;
    let cancelled = false;
    patientsApi
      .detail(patientId)
      .then((p) => {
        if (!cancelled) setPowers(recordPowers(p));
      })
      .catch(() => {
        if (!cancelled) setPowers(NO_POWERS);
      });
    return () => {
      cancelled = true;
    };
  }, [patientId]);
  return powers;
}
