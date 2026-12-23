"use client";

import { type MouseEvent, type ReactNode, useEffect, useRef, useState } from "react";

interface Props {
  label: ReactNode;
  /** Read after the label by assistive technology, where the label alone
   *  ("More") would name several buttons of the same page. */
  about?: string;
  title?: string;
  /** Close as soon as something inside is activated. Off for a panel that
   *  holds controls (theme, language) the person may use one after another. */
  closeOnSelect?: boolean;
  children: ReactNode;
}

/**
 * Button that discloses a panel of further actions. A disclosure and not an
 * ARIA menu: the panels hold links and form controls, which ``role="menu"``
 * does not allow and which screen readers then announce wrongly.
 */
export default function HeaderMenu({ label, about, title, closeOnSelect = true, children }: Props) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointer = (e: PointerEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      setOpen(false);
      buttonRef.current?.focus();
    };
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  // Bubbled through React and not a native listener: a native one runs below
  // React's own, and closing there removes the button before its click is
  // delivered, so nothing in the panel ever ran.
  const onPanelClick = (e: MouseEvent) => {
    if (closeOnSelect && (e.target as Element).closest("a, button")) setOpen(false);
  };

  return (
    <div ref={ref} className="header-menu">
      <button
        ref={buttonRef}
        type="button"
        className="header-menu__button"
        aria-expanded={open}
        title={title}
        onClick={() => setOpen((v) => !v)}
      >
        {label}
        {about && <span className="visually-hidden"> {about}</span>}
        <span aria-hidden className="header-menu__caret" />
      </button>
      {open && (
        // biome-ignore lint/a11y/useKeyWithClickEvents: it only follows clicks of the controls inside, which the keyboard fires too.
        <div className="header-menu__panel" onClick={onPanelClick}>
          {children}
        </div>
      )}
    </div>
  );
}
