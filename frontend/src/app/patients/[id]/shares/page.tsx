"use client";

// The people and links of a record live in its own tab. This address is in
// older emails and bookmarks, so it leads there.

import { useParams, useRouter } from "next/navigation";
import { useEffect } from "react";

export default function PatientSharesRedirect() {
  const router = useRouter();
  const { id } = useParams<{ id: string }>();
  useEffect(() => {
    router.replace(`/patients/${id}?view=shares`);
  }, [id, router]);
  return null;
}
