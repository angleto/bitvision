import type { ReactNode } from "react";

/** The landmark a screen reader jumps to, for the pages that are one form. */
export default function MainLayout({ children }: { children: ReactNode }) {
  return <main>{children}</main>;
}
