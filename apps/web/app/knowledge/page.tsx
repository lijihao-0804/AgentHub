"use client";

import TechnicalDetails from "@/components/ui/technical-details";
import Link from "next/link";
import { useCallback, useDeferredValue, useEffect, useRef, useState, type FormEvent } from "react";

import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import { CatalogEmptyNotice, CatalogPageHeader, CatalogToolbar } from "@/components/catalog/catalog-layout";
import ChunkingSelect, { selectedChunking } from "@/components/knowledge/chunking-select";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { errorHintKey, type AuthInput } from "@/lib/api/client";
import { createKnowledgeBase, listKnowledgeBases, type KnowledgeBase } from "@/lib/api/knowledge";
import { useI18n } from "@/i18n/provider";

export default function KnowledgeBasesPage() {
  const { t, locale, formatDateTime, formatCount } = useI18n();
  const { connected, sessionId, workspaceId, permissions } = useFrontendSession();
  const canCreate = permissions?.includes("knowledge_create") === true;

  const load = useCallback((auth: AuthInput) => listKnowledgeBases(auth), []);
  const bases = useWorkspaceData<KnowledgeBase[]>(load, `knowledge-bases:${workspaceId}`);
  const mutation = useWorkspaceMutation(`knowledge-bases:${workspaceId}`);

  const [name, setName] = useState("");
  const createTrigger = useRef<HTMLButtonElement>(null);
  const [showForm, setShowForm] = useState(false);
  const [search, setSearch] = useState("");
  const deferredSearch = useDeferredValue(search);

  useEffect(() => {
    setName("");
    setShowForm(false);
    setSearch("");
  }, [sessionId]);

  const copy = locale === "zh-CN"
    ? {
        searchLabel: "搜索知识库",
        searchPlaceholder: "名称或知识库 ID",
        clearSearch: "清空搜索",
        result: (visible: number, total: number) => visible === total ? `共 ${formatCount(total)} 个知识库` : `匹配 ${formatCount(visible)} 个，共 ${formatCount(total)} 个`,
        noMatch: "没有匹配的知识库",
        noMatchHint: "换个关键词，或清空搜索查看全部。",
      }
    : {
        searchLabel: "Search knowledge bases",
        searchPlaceholder: "Name or ID",
        clearSearch: "Clear search",
        result: (visible: number, total: number) => visible === total ? `${formatCount(total)} ${total === 1 ? "knowledge base" : "knowledge bases"}` : `${formatCount(visible)} of ${formatCount(total)}`,
        noMatch: "No matching knowledge bases",
        noMatchHint: "Try another term or clear the search.",
      };

  if (!connected) {
    return (
      <div className="page glass-build" data-build-area="knowledge">
        <header className="page-header">
          <h1>{t("knowledge.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.knowledge" />
      </div>
    );
  }

  const list = bases.data ?? [];
  const normalizedSearch = deferredSearch.trim().toLocaleLowerCase(locale);
  const filteredBases = normalizedSearch
    ? list.filter((base) =>
        [base.name, base.id].some((value) => value.toLocaleLowerCase(locale).includes(normalizedSearch)),
      )
    : list;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canCreate) return;
    const strategy = selectedChunking(event.currentTarget);
    const result = await mutation.run((auth) => createKnowledgeBase(auth, { name: name.trim(), chunking_strategy: strategy }));
    if (result) {
      setName("");
      setShowForm(false);
      bases.reload();
    }
  }

  return (
    <div className="page glass-build" data-build-area="knowledge">
      <CatalogPageHeader
        title={t("knowledge.title")}
        actions={
          <>
            <Link className="button button-ghost" href="/knowledge/playground">
              {t("knowledge.openPlayground")}
            </Link>
            <Link className="button button-ghost" href="/knowledge/wiki">
              {locale === "zh-CN" ? "Wiki 工作台" : "Wiki workbench"}
            </Link>
            <button
              type="button"
              className="button button-primary"
              ref={createTrigger}
              aria-expanded={showForm}
              aria-controls="catalog-create"
              disabled={!canCreate}
              title={!canCreate ? t("agents.noPermissionHint") : undefined}
              onClick={() => {
                setShowForm((value) => !value);
                setName("");
              }}
            >
              {t("knowledge.createBase")}
            </button>
          </>
        }
      />

      {/* Documents live inside a knowledge base; say so where the list is. */}
      <p className="state-hint">{t("knowledge.uploadLocationHint")}</p>

      <div className="build-create-grid">
        <section id="catalog-create" className="build-create-rail" aria-label={t("knowledge.createBase")} hidden={!showForm}>
          {showForm && (
            <form className="eval-form" onSubmit={submit} noValidate>
              <p className="eval-form-title">{t("knowledge.createBase")}</p>
              <label>
                {t("knowledge.baseName")}
                <input value={name} onChange={(event) => setName(event.target.value)} maxLength={200} />
              </label>
              <ChunkingSelect />
              <InlineError error={mutation.error} fallback={t("errors.requestFailed")} />
              <div className="form-actions">
                <button
                  type="submit"
                  className="button button-primary"
                  disabled={!canCreate || mutation.pending || !name.trim()}
                >
                  {t("knowledge.createBase")}
                </button>
                <button type="button" className="button button-ghost" onClick={() => {
                    setShowForm(false);
                    createTrigger.current?.focus();
                  }}>
                  {t("session.cancel")}
                </button>
              </div>
            </form>
          )}
        </section>
        <Panel ariaLabel={t("knowledge.bases")}>
          {bases.error && (
            <ErrorState
              code={bases.error.code}
              message={bases.error.message || t("errors.loadKnowledgeBases")}
              hint={errorHintKey(bases.error) ? t(errorHintKey(bases.error)!) : undefined}
              onRetry={bases.reload}
            />
          )}
          {bases.loading && !bases.error && <LoadingState />}
          {bases.loaded && !bases.error && list.length > 0 && (
            <CatalogToolbar
              searchLabel={copy.searchLabel}
              searchPlaceholder={copy.searchPlaceholder}
              searchValue={search}
              onSearchChange={setSearch}
              resultLabel={copy.result(filteredBases.length, list.length)}
              clearLabel={copy.clearSearch}
            >
              <button type="button" className="button button-ghost" onClick={bases.reload} disabled={bases.loading}>
                {t("common.refresh")}
              </button>
            </CatalogToolbar>
          )}
          {bases.loaded && !bases.error && list.length === 0 && (
            <EmptyState
              title={t("knowledge.noBases")}
              hint={t("knowledge.noBasesHint")}
              actions={canCreate && !showForm && (
                <button type="button" className="button button-primary" onClick={() => {
                  setShowForm(true);
                  createTrigger.current?.focus();
                }}>
                  {t("knowledge.createBase")}
                </button>
              )}
            />
          )}

          {bases.loaded && !bases.error && list.length > 0 && filteredBases.length === 0 && (
            <CatalogEmptyNotice title={copy.noMatch} hint={copy.noMatchHint} />
          )}

          {filteredBases.length > 0 && (
            <div className="data-table">
              <table>
                <thead>
                  <tr>
                    <th scope="col">{t("knowledge.baseName")}</th>
                    <th scope="col">{t("common.technicalDetails")}</th>
                    <th scope="col">{t("common.created")}</th>
                    <th scope="col">{t("common.actions")}</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredBases.map((base) => (
                    <tr key={base.id}>
                      <td data-label={t("knowledge.baseName")}>
                        <Link href={`/knowledge/${base.id}`}>{base.name}</Link>
                      </td>
                      <td data-label={t("common.technicalDetails")}>
                        <TechnicalDetails value={{ id: base.id }} />
                      </td>
                      <td data-label={t("common.created")}>
                        {base.created_at ? formatDateTime(base.created_at) : t("common.none")}
                      </td>
                      <td data-label={t("common.actions")}>
                        <Link className="button button-ghost" href={`/knowledge/${base.id}`}>
                          {t("knowledge.manageDocuments")}
                        </Link>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
      </div>
    </div>
  );
}
