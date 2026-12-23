"use client";

import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import {
  type ThemeMode,
  getStoredTheme,
  initTheme,
  setTheme,
  subscribeTheme,
} from "@/lib/themeToggle";

interface Props {
  className?: string;
}

const MODES: ThemeMode[] = ["light", "dark", "auto"];

const ICONS: Record<ThemeMode, string> = { light: "☀", dark: "☾", auto: "◐" };

/**
 * Click cycles light → dark → auto.
 * Mounts `initTheme()` on first render so the stored mode survives reloads.
 */
export default function ThemeToggle({ className }: Props) {
  const t = useTranslations("themeToggle");
  const [mode, setMode] = useState<ThemeMode>("dark");

  useEffect(() => {
    const cleanup = initTheme();
    setMode(getStoredTheme());
    const unsub = subscribeTheme((m) => setMode(m));
    return () => {
      cleanup();
      unsub();
    };
  }, []);

  const cycle = () => {
    const idx = MODES.indexOf(mode);
    setTheme(MODES[(idx + 1) % MODES.length]);
  };

  const label = t(mode);

  return (
    <button
      type="button"
      onClick={cycle}
      aria-label={label}
      title={label}
      className={className ?? "viewer-chip-btn"}
    >
      <span aria-hidden>{ICONS[mode]}</span>
    </button>
  );
}
