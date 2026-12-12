"use client";

import Link from "next/link";
import type { ReactNode } from "react";

import type { MessageKey } from "@/i18n/messages";
import { useI18n } from "@/i18n/provider";

const settingsSections = {
  "/settings": "settings.title",
  "/settings/models": "settings.models.title",
  "/settings/members": "settings.members.title",
} satisfies Record<string, MessageKey>;

export default function SettingsLayout({
  active,
  children,
}: {
  active: keyof typeof settingsSections;
  children: ReactNode;
}) {
  const { t } = useI18n();

  return (
    <div className="page glass-settings">
      <header className="glass-settings-header">
        <h1>{t(settingsSections[active])}</h1>
      </header>
      <div className="glass-settings-layout">
        <nav className="glass-settings-nav" aria-label={t("settings.title")}>
          {Object.entries(settingsSections).map(([href, title]) => (
            <Link key={href} href={href} aria-current={href === active ? "page" : undefined}>
              {t(title)}
            </Link>
          ))}
        </nav>
        <div className="glass-settings-content">{children}</div>
      </div>
    </div>
  );
}
