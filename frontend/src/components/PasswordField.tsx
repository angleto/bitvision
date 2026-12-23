"use client";

import { useTranslations } from "next-intl";
import { useId, useState } from "react";

interface Props {
  label: string;
  value: string;
  onChange: (value: string) => void;
  autoComplete: "current-password" | "new-password";
  minLength?: number;
}

/** A password box that can be read back: on a phone, a typing mistake nobody
 *  can see is what sends people to "forgot password". */
export default function PasswordField({ label, value, onChange, autoComplete, minLength }: Props) {
  const t = useTranslations("passwordField");
  const id = useId();
  const [shown, setShown] = useState(false);
  return (
    <div className="password-field">
      <label htmlFor={id}>{label}</label>
      <div>
        <input
          id={id}
          type={shown ? "text" : "password"}
          autoComplete={autoComplete}
          autoCapitalize="none"
          spellCheck={false}
          required
          minLength={minLength}
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
        <button
          type="button"
          className="link-btn"
          aria-pressed={shown}
          aria-controls={id}
          onClick={() => setShown((v) => !v)}
        >
          {shown ? t("hide") : t("show")}
        </button>
      </div>
    </div>
  );
}
