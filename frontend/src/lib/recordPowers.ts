/**
 * What the caller may do on one health record, read from the list the server
 * computed for them. Screens ask this and never compare subject ids: the rule
 * that decides lives on the server, and a button appears only where the
 * request behind it is accepted.
 */
import type { Patient } from "@/lib/api";

export interface RecordPowers {
  /** Write straight into the record: documents, notes, folders, profile. */
  canWrite: boolean;
  /** Create, list and stop shares. */
  canShare: boolean;
  /** Add and remove people, give them access, set how they are notified. */
  canManagePeople: boolean;
  /** Delete material, or move it to another record. */
  canDelete: boolean;
  /** Say which contact is the patient, and take it back. */
  canNameHolder: boolean;
}

export const NO_POWERS: RecordPowers = {
  canWrite: false,
  canShare: false,
  canManagePeople: false,
  canDelete: false,
  canNameHolder: false,
};

export function recordPowers(patient: Pick<Patient, "my_permissions"> | null): RecordPowers {
  const held = new Set(patient?.my_permissions ?? []);
  return {
    canWrite: held.has("write:report"),
    canShare: held.has("share"),
    canManagePeople: held.has("share:delegate"),
    canDelete: held.has("delete"),
    canNameHolder: held.has("transfer:ownership"),
  };
}
