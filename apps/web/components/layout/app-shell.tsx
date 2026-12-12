"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { Fragment, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";

import { LocaleProvider, useI18n } from "@/i18n/provider";
import type { MessageKey } from "@/i18n/messages";
import {
  FrontendSessionProvider,
  useFrontendSession,
} from "@/components/providers/session-provider";
import LanguageSwitcher from "@/components/layout/language-switcher";
import ThemeSwitcher from "@/components/layout/theme-switcher";
import { ThemeProvider } from "@/components/providers/theme-provider";
import WorkspaceSelector from "@/components/layout/workspace-selector";
import PageFinder from "@/components/layout/page-finder";
import UserMenu from "@/components/layout/user-menu";
import { RouteTitle } from "@/components/layout/route-title";
import { AutoBreadcrumbs } from "@/components/layout/breadcrumbs";
import Icon, { type IconName } from "@/components/ui/icon";
import BrandMark from "@/components/ui/brand-mark";
import { moveGlassHighlight } from "@/components/ui/glass-highlight";
import { getObservabilityNavCounts } from "@/lib/api/observability";

type NavItem = {
  href: string;
  labelKey: MessageKey;
  icon: IconName;
  match: (pathname: string) => boolean;
  /** Live counter source; hidden while zero or unknown. */
  badge?: keyof NavCounts;
};

type NavGroup = {
  headingKey: MessageKey;
  items: NavItem[];
};

type NavCounts = { approvalsPending: number | null; running: number | null };

/**
 * One lightweight summary poll keeps the two operational counters useful
 * without making the shell own any page data. Workspace credentials are read
 * from the existing in-memory session provider.
 */
function useNavCounts(): NavCounts {
  const { connected, workspaceId, accessToken } = useFrontendSession();
  const [counts, setCounts] = useState<NavCounts>({
    approvalsPending: null,
    running: null,
  });

  useEffect(() => {
    if (!connected) {
      setCounts({ approvalsPending: null, running: null });
      return;
    }

    let cancelled = false;
    const load = () => {
      if (document.hidden) return;
      getObservabilityNavCounts({ workspaceId, accessToken })
        .then((summary) => {
          if (cancelled) return;
          setCounts({
            approvalsPending: summary.approvals_pending,
            running: summary.running_count,
          });
        })
        .catch(() => {
          if (!cancelled) {
            setCounts({ approvalsPending: null, running: null });
          }
        });
    };

    load();
    const interval = window.setInterval(load, 30_000);
    document.addEventListener("visibilitychange", load);
    return () => {
      cancelled = true;
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", load);
    };
  }, [accessToken, connected, workspaceId]);

  return counts;
}

function prefixMatch(prefix: string) {
  return (pathname: string) => {
    return pathname === prefix || pathname.startsWith(`${prefix}/`);
  };
}

const SIDEBAR_STORAGE_KEY = "agenthub:sidebar-collapsed";

const PRIMARY_GROUPS: NavGroup[] = [
  {
    headingKey: "nav.workspaceGroup",
    items: [
      {
        href: "/",
        labelKey: "nav.home",
        icon: "workspace",
        match: (pathname) => pathname === "/",
      },
      {
        href: "/dashboard",
        labelKey: "nav.dashboard",
        icon: "dashboard",
        match: prefixMatch("/dashboard"),
      },
    ],
  },
  {
    headingKey: "nav.buildGroup",
    items: [
      {
        href: "/agents",
        labelKey: "nav.agents",
        icon: "agents",
        match: prefixMatch("/agents"),
      },
      {
        href: "/knowledge",
        labelKey: "nav.knowledge",
        icon: "knowledge",
        match: prefixMatch("/knowledge"),
      },
      {
        href: "/tools",
        labelKey: "nav.tools",
        icon: "tools",
        match: prefixMatch("/tools"),
      },
    ],
  },
  {
    headingKey: "nav.operateGroup",
    items: [
      {
        href: "/runs",
        labelKey: "nav.runs",
        icon: "runs",
        match: prefixMatch("/runs"),
        badge: "running",
      },
      {
        href: "/approvals",
        labelKey: "nav.approvals",
        icon: "approvals",
        match: prefixMatch("/approvals"),
        badge: "approvalsPending",
      },
      {
        href: "/evaluations",
        labelKey: "nav.evaluations",
        icon: "evaluations",
        match: prefixMatch("/evaluations"),
      },
    ],
  },
  {
    headingKey: "nav.configureGroup",
    items: [
      {
        href: "/settings",
        labelKey: "nav.settings",
        icon: "settings",
        match: prefixMatch("/settings"),
      },
    ],
  },
];

const APP_GROUP: NavGroup = {
  headingKey: "nav.applications",
  items: [
    {
      href: "/research",
      labelKey: "nav.research",
      icon: "research",
      match: prefixMatch("/research"),
    },
    {
      href: "/incidents",
      labelKey: "nav.incidents",
      icon: "incidents",
      match: prefixMatch("/incidents"),
    },
    {
      href: "/analytics",
      labelKey: "nav.analytics",
      icon: "analytics",
      match: prefixMatch("/analytics"),
    },
    {
      href: "/support",
      labelKey: "nav.support",
      icon: "support",
      match: prefixMatch("/support"),
    },
  ],
};

const NAV_GROUPS: NavGroup[] = [
  PRIMARY_GROUPS[0],
  APP_GROUP,
  ...PRIMARY_GROUPS.slice(1),
];

/** Routes rendered without the control-plane chrome. */
const AUTH_ROUTES = ["/login", "/register"];

function isAuthRoute(pathname: string): boolean {
  return AUTH_ROUTES.some(
    (route) => pathname === route || pathname.startsWith(`${route}/`),
  );
}

const SidebarToggleGlyph = (
  <svg aria-hidden="true" fill="none" viewBox="0 0 24 24">
    <rect
      height="15.5"
      rx="2.2"
      stroke="currentColor"
      strokeWidth="1.7"
      width="17"
      x="3.5"
      y="4.25"
    />
    <path d="M9 4.8v14.4" stroke="currentColor" strokeWidth="1.7" />
  </svg>
);

const MenuGlyph = (
  <svg aria-hidden="true" fill="none" viewBox="0 0 24 24">
    <path
      d="M5 7h14M5 12h14M5 17h14"
      stroke="currentColor"
      strokeLinecap="round"
      strokeWidth="1.8"
    />
  </svg>
);

function NavLink({
  item,
  label,
  badge,
  badgeTitle,
  active,
  onNavigate,
}: {
  item: NavItem;
  label: string;
  badge: string | null;
  badgeTitle: string | undefined;
  active: boolean;
  onNavigate: () => void;
}) {
  return (
    <li>
      <Link
        href={item.href}
        className={`nav-link${active ? " nav-link-active" : ""}`}
        aria-current={active ? "page" : undefined}
        aria-label={badgeTitle ? `${label}, ${badgeTitle}` : label}
        title={label}
        onClick={onNavigate}
      >
        <span className="nav-link-label">
          <Icon name={item.icon} size={18} />
          <span className="nav-link-text">{label}</span>
        </span>
        {badge !== null && (
          <span
            className={`nav-badge${item.badge === "approvalsPending" ? " nav-badge-urgent" : ""}`}
            title={badgeTitle}
          >
            {badge}
          </span>
        )}
      </Link>
    </li>
  );
}

function SidebarContent({ onNavigate }: { onNavigate: () => void }) {
  const { t, formatNumber } = useI18n();
  const counts = useNavCounts();
  const pathname = usePathname() ?? "";
  const navRef = useRef<HTMLElement>(null);

  useLayoutEffect(() => {
    const nav = navRef.current;
    const activeLink = nav?.querySelector<HTMLElement>('a[aria-current="page"]');
    if (!nav || !activeLink) {
      nav?.removeAttribute("data-lens");
      return;
    }

    const trackActiveLink = () => {
      const row = activeLink.getBoundingClientRect();
      const track = nav.getBoundingClientRect();
      nav.style.setProperty("--nav-lens-top", `${row.top - track.top}px`);
      nav.style.setProperty("--nav-lens-height", `${row.height}px`);
      nav.dataset.lens = "ready";
    };
    trackActiveLink();
    const resize = new ResizeObserver(trackActiveLink);
    resize.observe(nav);
    resize.observe(activeLink);
    return () => resize.disconnect();
  }, [pathname]);

  return (
    <>
      <div className="sidebar-brand">
        <Link
          href="/"
          className="brand-link"
          aria-label={`AgentHub, ${t("nav.home")}`}
          onClick={onNavigate}
        >
          <span className="brand-mark"><BrandMark className="brand-mark-glyph" /></span>
          <span className="brand-copy">
            <span className="brand-name">AgentHub</span>
          </span>
        </Link>
        <button type="button" className="shell-control drawer-close" aria-label={t("shell.closeMenu")} onClick={onNavigate}>
          <svg aria-hidden="true" fill="none" viewBox="0 0 24 24"><path d="m7 7 10 10M17 7 7 17" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" /></svg>
        </button>
      </div>

      <nav className="sidebar-nav" aria-label={t("shell.primaryNav")} ref={navRef}>
        <div className="sidebar-selection-lens" aria-hidden="true" />
        {NAV_GROUPS.map((group) => (
          <section className="nav-group" key={group.headingKey}>
            <h2 className={group.headingKey === "nav.configureGroup" || group.headingKey === "nav.workspaceGroup" ? "sr-only" : "nav-group-heading"}>{t(group.headingKey)}</h2>
            <ul>
              {group.items.map((item) => {
                const rawCount = item.badge ? counts[item.badge] : null;
                const showBadge = rawCount !== null && rawCount > 0;
                const badgeTitle = !showBadge
                  ? undefined
                  : item.badge === "approvalsPending"
                    ? t("nav.badgePending", { count: rawCount })
                    : t("nav.badgeRunning", { count: rawCount });
                return (
                  <NavLink
                    item={item}
                    label={t(item.labelKey)}
                    badge={showBadge ? formatNumber(rawCount) : null}
                    badgeTitle={badgeTitle}
                    active={item.match(pathname)}
                    onNavigate={onNavigate}
                    key={item.href}
                  />
                );
              })}
            </ul>
          </section>
        ))}
      </nav>

    </>
  );
}

export default function AppShell({ children }: { children: ReactNode }) {
  return (
    <ThemeProvider>
      <LocaleProvider>
        <FrontendSessionProvider>
          <RouteTitle />
          <ShellGate>{children}</ShellGate>
        </FrontendSessionProvider>
      </LocaleProvider>
    </ThemeProvider>
  );
}

/**
 * Routes traffic between the auth pages and the control-plane shell. The
 * session provider remains the sole authentication boundary.
 */
function ShellGate({ children }: { children: ReactNode }) {
  const { status } = useFrontendSession();
  const pathname = usePathname() ?? "";
  const router = useRouter();
  const onAuthRoute = isAuthRoute(pathname);

  useEffect(() => {
    if (status === "UNAUTHENTICATED" && !onAuthRoute) router.replace("/login");
    if (status === "AUTHENTICATED" && onAuthRoute) router.replace("/");
  }, [onAuthRoute, router, status]);

  if (status === "BOOTSTRAPPING") return <BootstrapScreen />;
  if (onAuthRoute) {
    return status === "AUTHENTICATED" ? (
      <BootstrapScreen />
    ) : (
      <div className="auth-frame">{children}</div>
    );
  }
  if (status === "UNAUTHENTICATED") return <BootstrapScreen />;
  return <ShellChrome>{children}</ShellChrome>;
}

function BootstrapScreen() {
  const { t } = useI18n();
  return (
    <div className="auth-frame">
      <div className="state-block state-loading" role="status" aria-live="polite">
        <span className="loading-bar" aria-hidden="true" />
        <span>{t("common.loading")}</span>
      </div>
    </div>
  );
}

function ShellChrome({ children }: { children: ReactNode }) {
  const { t } = useI18n();
  const { workspaceId, sessionId } = useFrontendSession();
  const pathname = usePathname() ?? "";
  const [navOpen, setNavOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const sidebarRef = useRef<HTMLElement>(null);

  useEffect(() => {
    try {
      if (window.localStorage.getItem(SIDEBAR_STORAGE_KEY) === "1") {
        setSidebarCollapsed(true);
      }
    } catch {
      // Ignore storage access errors in private browsing.
    }
  }, []);

  const toggleSidebar = () => {
    setSidebarCollapsed((value) => {
      const next = !value;
      try {
        window.localStorage.setItem(SIDEBAR_STORAGE_KEY, next ? "1" : "0");
      } catch {
        // Ignore storage write errors.
      }
      return next;
    });
  };

  useEffect(() => {
    const onShortcut = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "b") {
        event.preventDefault();
        toggleSidebar();
      }
    };
    window.addEventListener("keydown", onShortcut);
    return () => window.removeEventListener("keydown", onShortcut);
  }, []);

  useEffect(() => {
    setNavOpen(false);
  }, [pathname]);

  useEffect(() => {
    document.body.classList.toggle("nav-open", navOpen);
    return () => document.body.classList.remove("nav-open");
  }, [navOpen]);

  useEffect(() => {
    const desktop = window.matchMedia("(min-width: 901px)");
    const closeOnDesktop = (event: MediaQueryListEvent) => {
      if (event.matches) setNavOpen(false);
    };
    desktop.addEventListener("change", closeOnDesktop);
    return () => desktop.removeEventListener("change", closeOnDesktop);
  }, []);

  useEffect(() => {
    if (!navOpen) return;
    sidebarRef.current?.querySelector<HTMLButtonElement>(".drawer-close")?.focus();

    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setNavOpen(false);
        return;
      }
      if (event.key !== "Tab" || !sidebarRef.current) return;
      const focusable = [
        ...sidebarRef.current.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      ].filter((element) => element.getClientRects().length > 0);
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      if (menuButtonRef.current?.getClientRects().length) menuButtonRef.current.focus();
    };
  }, [navOpen]);

  return (
    <div
      className="app-shell"
      data-sidebar={sidebarCollapsed ? "collapsed" : "open"}
    >
      <a className="skip-link" href="#app-content" inert={navOpen}>
        {t("shell.skipToContent")}
      </a>

      <aside
        className="sidebar"
        id="app-sidebar"
        ref={sidebarRef}
        role={navOpen ? "dialog" : undefined}
        aria-modal={navOpen || undefined}
        aria-label={navOpen ? t("shell.primaryNav") : undefined}
      >
        <SidebarContent key={`${sessionId}:${workspaceId}`} onNavigate={() => setNavOpen(false)} />
      </aside>

      {navOpen && (
        <button
          type="button"
          className="sidebar-scrim"
          tabIndex={-1}
          aria-hidden="true"
          aria-label={t("shell.closeMenu")}
          onClick={() => setNavOpen(false)}
        />
      )}

      <div className="app-frame" inert={navOpen}>
        <header className="topbar" onPointerMove={moveGlassHighlight}>
          <button
            type="button"
            className="shell-control sidebar-toggle"
            aria-label={t(
              sidebarCollapsed ? "shell.expandSidebar" : "shell.collapseSidebar",
            )}
            aria-controls="app-sidebar"
            aria-expanded={!sidebarCollapsed}
            title={t(
              sidebarCollapsed ? "shell.expandSidebar" : "shell.collapseSidebar",
            )}
            onClick={toggleSidebar}
          >
            {SidebarToggleGlyph}
          </button>

          <button
            type="button"
            className="shell-control nav-toggle"
            ref={menuButtonRef}
            aria-label={t("shell.menu")}
            title={t("shell.menu")}
            aria-expanded={navOpen}
            aria-controls="app-sidebar"
            onClick={() => setNavOpen((open) => !open)}
          >
            {MenuGlyph}
          </button>

          <WorkspaceSelector />
          <span className="topbar-spacer" aria-hidden="true" />
          <PageFinder groups={NAV_GROUPS} />
          <div className="topbar-actions">
            <ThemeSwitcher />
            <LanguageSwitcher />
            <UserMenu />
          </div>
        </header>

        <main className="app-content" id="app-content" tabIndex={-1}>
          <AutoBreadcrumbs />
          <Fragment key={`${sessionId}:${workspaceId}`}>{children}</Fragment>
        </main>
      </div>
    </div>
  );
}
