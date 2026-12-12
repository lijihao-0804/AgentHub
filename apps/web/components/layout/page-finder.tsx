"use client";

import Link from "next/link";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { usePathname } from "next/navigation";

import Icon, { type IconName } from "@/components/ui/icon";
import { moveGlassHighlight } from "@/components/ui/glass-highlight";
import { useI18n } from "@/i18n/provider";
import type { MessageKey } from "@/i18n/messages";

type Destination = { href: string; labelKey: MessageKey; icon: IconName };
type Group = { headingKey: MessageKey; items: Destination[] };

function matchRank(query: string, label: string, href: string, group: string): number {
  if (!query || label.startsWith(query) || href.startsWith(query)) return 0;
  if (label.split(/\s+/).some((word) => word.startsWith(query))) return 1;
  if (label.includes(query) || href.includes(query)) return 2;
  return group.includes(query) ? 3 : -1;
}

export default function PageFinder({ groups }: { groups: Group[] }) {
  const { t, locale } = useI18n();
  const pathname = usePathname();
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const results = useRef<HTMLElement>(null);
  const [query, setQuery] = useState("");
  const [scope, setScope] = useState<MessageKey | null>(null);
  const [activeHref, setActiveHref] = useState("");
  const zh = locale === "zh-CN";
  const label = zh ? "查找页面" : "Find a page";

  function open() {
    setQuery("");
    setScope(null);
    setActiveHref("");
    if (!dialog.current?.open) dialog.current?.showModal();
    input.current?.focus();
  }

  useEffect(() => {
    function shortcut(event: globalThis.KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey &&
          !event.isComposing && event.key.toLowerCase() === "k") {
        if (document.body.classList.contains("nav-open")) return;
        if (document.querySelector("dialog[open]") && !dialog.current?.open) return;
        event.preventDefault();
        open();
      }
    }
    document.addEventListener("keydown", shortcut);
    return () => document.removeEventListener("keydown", shortcut);
  }, []);

  useEffect(() => { dialog.current?.close(); }, [pathname]);

  const term = query.trim().toLocaleLowerCase(locale);
  const matches = groups.flatMap(({ headingKey, items }) => {
    if (scope && scope !== headingKey) return [];
    const group = t(headingKey);
    return items.flatMap((item) => {
      const title = t(item.labelKey);
      const rank = matchRank(term, title.toLocaleLowerCase(locale), item.href, group.toLocaleLowerCase(locale));
      return rank < 0 ? [] : [{ ...item, title, group, rank }];
    });
  }).sort((left, right) => left.rank - right.rank);
  const selected = matches.find((item) => item.href === activeHref) ?? matches[0];

  function handleSearchKey(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Backspace" && !query && scope) {
      setScope(null);
      setActiveHref("");
      return;
    }

    const current = matches.findIndex((item) => item.href === activeHref);
    const links = results.current?.querySelectorAll<HTMLAnchorElement>("a");
    if (event.key === "Enter" && selected) {
      event.preventDefault();
      links?.[Math.max(0, current)]?.click();
    }
    if (!matches.length || (event.key !== "ArrowDown" && event.key !== "ArrowUp")) return;
    event.preventDefault();
    const next = event.key === "ArrowDown" ? current + 1 : current < 0 ? matches.length - 1 : current - 1;
    const index = (next + matches.length) % matches.length;
    setActiveHref(matches[index].href);
    links?.[index]?.scrollIntoView({ block: "nearest" });
  }

  return (
    <>
      <button className="finder-trigger shell-control" type="button" onClick={open}
        title={label + " (Ctrl / ⌘ K)"} aria-label={label} aria-haspopup="dialog" aria-keyshortcuts="Control+K Meta+K">
        <Icon name="search" size={16} /><span>{label}</span><kbd aria-hidden="true">Ctrl / ⌘ K</kbd>
      </button>
      <dialog ref={dialog} className="page-finder" aria-label={label}
        onClick={(event) => { if (event.target === dialog.current) dialog.current.close(); }}>
        <div className="finder-body" onPointerMove={moveGlassHighlight}>
          <div className="finder-input">
            <Icon name="search" size={22} />
            <input ref={input} type="search" value={query} aria-label={label}
              placeholder={zh ? "搜索页面…" : "Search pages…"}
              onChange={(event) => { setQuery(event.target.value); setActiveHref(""); }}
              onKeyDown={handleSearchKey} />
            <button type="button" onClick={() => dialog.current?.close()}
              aria-label={zh ? "关闭搜索" : "Close search"}>Esc</button>
          </div>
          <div className="finder-scopes" role="group" aria-label={zh ? "搜索范围" : "Search scope"}>
            {[null, ...groups.map(({ headingKey }) => headingKey)].map((key) => (
              <button key={key ?? "all"} type="button" aria-pressed={scope === key} onClick={() => {
                setScope(key);
                setActiveHref("");
                input.current?.focus();
              }}>{key ? t(key) : zh ? "全部" : "All"}</button>
            ))}
          </div>
          <nav className="finder-links" aria-label={label} ref={results}>
            {matches.map((item) => (
              <Link href={item.href} key={item.href} aria-current={item.href === pathname ? "page" : undefined}
                data-highlighted={item.href === selected?.href || undefined}
                onPointerMove={() => { if (activeHref !== item.href) setActiveHref(item.href); }}
                onFocus={() => setActiveHref(item.href)}
                onClick={() => dialog.current?.close()}>
                <span className="finder-result-icon"><Icon name={item.icon} size={18} /></span>
                {item.title}
                <small>{item.group}</small>
                <Icon name="arrowRight" size={15} />
              </Link>
            ))}
            {!matches.length && <p role="status">{zh ? "没有匹配的页面" : "No matching pages"}</p>}
          </nav>
          <div className="finder-footer" aria-hidden="true">
            <span><kbd>↑</kbd><kbd>↓</kbd> {zh ? "选择" : "Select"}</span>
            <span><kbd>↵</kbd> {zh ? "打开" : "Open"}</span>
          </div>
          <p className="sr-only" aria-live="polite">{selected?.title}</p>
        </div>
      </dialog>
    </>
  );
}
