"use client";

import { useTranslations } from "next-intl";
import Image from "next/image";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { type ReactNode, useEffect, useRef, useState } from "react";

import ActiveJobsPanel from "@/components/ActiveJobsPanel";
import HeaderMenu from "@/components/HeaderMenu";
import LanguageSwitcher from "@/components/LanguageSwitcher";
import ThemeToggle from "@/components/ThemeToggle";
import { useAuth } from "@/lib/auth-context";
import { initials } from "@/lib/initials";

export default function SiteHeader() {
  const { user, status, logout } = useAuth();
  const router = useRouter();
  const searchParams = useSearchParams();
  const [q, setQ] = useState(searchParams.get("q") ?? "");
  const t = useTranslations("site");
  // Mobile nav collapse: below ~768px the nav is hidden behind a
  // hamburger and rendered as an overlay panel, so the header (and the
  // page) never overflow horizontally on phones.
  const [menuOpen, setMenuOpen] = useState(false);
  const rowRef = useRef<HTMLDivElement>(null);
  const pathname = usePathname();
  // Close the mobile menu whenever the route changes (a nav link was
  // followed). Keyboard- and mouse-agnostic, so no click handler needed
  // on the nav itself.
  // biome-ignore lint/correctness/useExhaustiveDependencies: close on path change only
  useEffect(() => {
    setMenuOpen(false);
  }, [pathname]);

  // Defer auth-conditional chrome until after first client commit.
  // The server renders the unauthenticated tree (no token in
  // ``localStorage`` from inside Node); when localStorage carries a
  // session the client would otherwise render the authenticated tree
  // on the very first paint and mismatch the SSR HTML. Flipping the
  // gate inside ``useEffect`` guarantees the first render is identical
  // on both sides and the auth-dependent branches mount on the next
  // commit.
  const [hydrated, setHydrated] = useState(false);
  useEffect(() => {
    setHydrated(true);
  }, []);
  const isAuthed = hydrated && status === "ready" && !!user;

  // Close the mobile menu on outside pointerdown / Escape.
  useEffect(() => {
    if (!menuOpen) return;
    const onPointer = (e: PointerEvent) => {
      if (rowRef.current && !rowRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenuOpen(false);
    };
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  return (
    <header className="site-header">
      <div className="site-header__row" ref={rowRef}>
        <Link href={isAuthed ? "/patients" : "/"} className="site-header__logo">
          <Image
            src="/brand/wordmark.png"
            alt="bit.vision"
            width={160}
            height={32}
            priority
            style={{ height: 28, width: "auto" }}
          />
        </Link>
        {isAuthed && (
          <form
            className={
              pathname === "/patients"
                ? "site-header__search site-header__search--here"
                : "site-header__search"
            }
            onSubmit={(e) => {
              e.preventDefault();
              const query = q.trim();
              // Searches people, by name, tax code or outside number: the
              // patients list is what answers, so that is what it offers.
              router.push(query ? `/patients?q=${encodeURIComponent(query)}` : "/patients");
            }}
          >
            <input
              type="search"
              aria-label={t("searchPlaceholder")}
              placeholder={t("searchPlaceholder")}
              value={q}
              onChange={(e) => setQ(e.target.value)}
            />
          </form>
        )}
        <button
          type="button"
          className="site-header__menu-toggle ghost"
          aria-label={t("menuToggle")}
          aria-expanded={menuOpen}
          aria-controls="site-header-nav"
          onClick={() => setMenuOpen((o) => !o)}
        >
          ☰
        </button>
        <nav
          id="site-header-nav"
          className={menuOpen ? "site-header__nav is-open" : "site-header__nav"}
        >
          {isAuthed && (
            <>
              <NavLink href="/patients">{t("patients")}</NavLink>
              <NavLink href="/upload">{t("upload")}</NavLink>
              <NavLink href="/search">{t("search")}</NavLink>
              <HeaderMenu label={t("more")}>
                <Link href="/tags">{t("tags")}</Link>
                <Link href="/search/visual">{t("visualSearch")}</Link>
                <Link href="/datasets">{t("datasets")}</Link>
              </HeaderMenu>
              {user.is_admin && (
                <HeaderMenu label={t("adminUsersLink")} title={t("adminUsersTitle")}>
                  <Link href="/admin">{t("adminMenuHubLink")}</Link>
                  <p className="header-menu__section">{t("adminMenuSectionAccess")}</p>
                  <Link href="/admin/users">{t("adminUsersMenuUsers")}</Link>
                  <p className="header-menu__section">{t("adminMenuSectionAI")}</p>
                  <Link href="/admin/llm-rates">{t("adminUsersMenuLlmRates")}</Link>
                  <Link href="/admin/llm-prompts">{t("adminUsersMenuLlmPrompts")}</Link>
                  <Link href="/admin/embeddings">{t("adminUsersMenuEmbeddings")}</Link>
                  <p className="header-menu__section">{t("adminMenuSectionSystem")}</p>
                  <Link href="/admin/settings">{t("adminUsersMenuSettings")}</Link>
                </HeaderMenu>
              )}
              <ActiveJobsPanel />
              <HeaderMenu
                title={user.email ?? undefined}
                closeOnSelect={false}
                label={
                  <>
                    <span aria-hidden className="avatar avatar--sm">
                      {initials(user.display_name)}
                    </span>
                    <span className="header-menu__name">{user.display_name}</span>
                  </>
                }
              >
                <Link href="/settings/shares">{t("myShares")}</Link>
                <Link href="/settings">{t("settings")}</Link>
                <div className="header-menu__controls">
                  <ThemeToggle className="ghost" />
                  <LanguageSwitcher />
                </div>
                <button type="button" onClick={logout}>
                  {t("logout")}
                </button>
              </HeaderMenu>
            </>
          )}
          {/* Only once the session is known: otherwise a signed-in person is
              shown "Log in" on every page load. */}
          {hydrated && status === "ready" && !user && (
            <>
              <Link href="/datasets">{t("datasets")}</Link>
              <ThemeToggle className="ghost" />
              <LanguageSwitcher />
              <Link href="/login">{t("login")}</Link>
              <Link href="/register" className="button-link">
                {t("register")}
              </Link>
            </>
          )}
        </nav>
      </div>
    </header>
  );
}

function NavLink({ href, children }: { href: string; children: ReactNode }) {
  const pathname = usePathname();
  // ``/search/visual`` has its own entry, so only the exact path or a
  // record below ``/patients`` marks a section as the current one.
  const current = pathname === href || (href === "/patients" && pathname.startsWith("/patients/"));
  return (
    <Link href={href} aria-current={current ? "page" : undefined}>
      {children}
    </Link>
  );
}
