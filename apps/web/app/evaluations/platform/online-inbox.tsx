"use client";

import Link from "next/link";
import { useState } from "react";

import Select from "@/components/ui/select";
import { EmptyState, ErrorState, LoadingState, Panel } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import TechnicalDetails from "@/components/ui/technical-details";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";
import { listDatasets, listDatasetVersions } from "@/lib/api/evaluation";
import { FEEDBACK_CATEGORIES, type FeedbackCategory } from "@/lib/api/feedback";

import {
  importCorrection, listSamples, nextAction, pageSize, reviewCorrection, sendCorrection,
  type Group, type Sample, type Signal,
} from "./online-inbox-api";

const labels: Record<Signal, [string, string]> = {
  RUN_FAILURE: ["运行失败", "Run failed"],
  NEEDS_ATTENTION: ["结果待核对", "Needs attention"],
  CANCELLED: ["已取消", "Cancelled"],
  EMPTY_OUTPUT: ["无输出", "Empty output"],
  SAFETY_VIOLATION: ["安全违规", "Safety violation"],
  REFUSAL: ["拒答", "Refusal"],
  NEGATIVE_FEEDBACK: ["负面反馈", "Negative feedback"],
};

export default function OnlineInbox() {
  const { locale, t, formatDateTime } = useI18n();
  const zh = locale === "zh-CN";
  const [group, setGroup] = useState<Group>("risk");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState("");
  const [draft, setDraft] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const key = `online-inbox:${group}:${offset}`;
  const page = useWorkspaceData(auth => listSamples(auth, group, offset), key);
  const mutation = useWorkspaceMutation(`${key}:${selected}`);

  function navigate(next: Group, start: number) {
    setSelected("");
    setDraft("");
    setSubmitted(false);
    setGroup(next);
    setOffset(start);
    if (group === next && offset === start) page.reload();
  }

  function updated() {
    setSubmitted(true);
    setSelected("");
    page.reload();
  }

  const busy = mutation.pending || page.loading;
  // A sample or its authorization can disappear while the reviewer is editing.
  const unavailable = [401, 403, 404].includes(mutation.error?.status ?? 0);
  return <Panel title={zh ? "在线异常审核" : "Online sample review"} actions={
    <button className="button button-ghost button-sm" disabled={busy}
      onClick={() => navigate(group, offset)}>{t("common.refresh")}</button>
  }>
    <div className="filter-pills">
      {(["risk", "ordinary"] as const).map(value => (
        <button key={value} aria-pressed={value === group} disabled={busy}
          className={value === group ? "filter-pill is-active" : "filter-pill"}
          onClick={() => navigate(value, 0)}>
          {value === "risk" ? (zh ? "有风险信号" : "Risk signals") : (zh ? "无风险信号" : "No risk signals")}
        </button>
      ))}
    </div>
    <p className="state-hint">{zh
      ? "仅列出本人普通线程的采样记录。未触发信号不代表回答正确，两组均不能用于估算总体错误率。"
      : "Only samples from your regular threads appear here. No signal does not imply correctness. Neither group estimates the overall error rate."}</p>
    {submitted && <p role="status">{zh ? "已保存。" : "Saved."} {draft && <Link href={draft}>{t("feedback.openDraft")}</Link>}</p>}
    {page.loading && <LoadingState />}
    {page.error && <ErrorState code={page.error.code} message={t("errors.requestFailed")} onRetry={page.reload} />}
    {unavailable && <p role="alert" className="inline-error">
      {zh ? "记录不可用或访问权限已变化，请刷新列表。" : "Record unavailable or access changed. Refresh the list."}
    </p>}
    {!unavailable && !page.loading && page.loaded && page.data && <>
      {!page.data.items.length && <EmptyState title={zh ? "本页暂无样本" : "No samples on this page"} />}
      <ul className="clean-list">
        {page.data.items.map(row => {
          const action = nextAction(row);
          const open = selected === row.sample_id;
          return <li key={row.sample_id} className="clean-row">
            <div className="clean-row-main">
              <span className="clean-row-title">{row.group === "ordinary"
                ? (zh ? "未触发风险信号" : "No risk signals")
                : row.signals.map(code => labels[code]?.[zh ? 0 : 1] ?? (zh ? "其他信号" : "Other signal")).join(" · ")}</span>
              <span className="clean-row-meta">{formatDateTime(row.created_at)} · {row.run_id.slice(0, 8)}</span>
              <div className="clean-row-main">
                <StatusBadge status={row.run_status} />
                {row.feedback_status && <StatusBadge status={row.feedback_status} label={t(`feedback.status.${row.feedback_status}`)} />}
                {action === "imported" && <span>{t("feedback.imported")}</span>}
                <Link prefetch={false} href={`/runs/${encodeURIComponent(row.run_id)}`}>{zh ? "核对运行与反馈" : "Check run and feedback"}</Link>
                {action && action !== "imported" && <button className="button button-ghost button-sm"
                  disabled={busy} aria-expanded={open} onClick={() => {
                    setDraft("");
                    setSubmitted(false);
                    setSelected(open ? "" : row.sample_id);
                  }}>
                  {open ? (zh ? "收起" : "Close") : action === "correct" ? (zh ? "提交纠正" : "Correct")
                    : action === "review" ? (zh ? "审核" : "Review") : t("feedback.importToDev")}
                </button>}
              </div>
              <TechnicalDetails value={{ sample_id: row.sample_id, policy_id: row.policy_id, run_id: row.run_id,
                feedback_id: row.feedback_id, review_version: row.review_version, imported_version_id: row.imported_version_id }} />
            </div>
            {open && <ReviewActions row={row} mutation={mutation} updated={updated} setDraft={setDraft} />}
          </li>;
        })}
      </ul>
      {(offset > 0 || page.data.has_more) && <div className="clean-row-actions">
        <button className="button button-ghost button-sm" disabled={busy || !offset}
          onClick={() => navigate(group, offset - pageSize)}>{t("snapshotPreview.previous")}</button>
        <span>{offset / pageSize + 1}</span>
        <button className="button button-ghost button-sm" disabled={busy || !page.data.has_more}
          onClick={() => navigate(group, offset + pageSize)}>{t("snapshotPreview.next")}</button>
      </div>}
    </>}
  </Panel>;
}

function ReviewActions({ row, mutation, updated, setDraft }: {
  row: Sample;
  mutation: ReturnType<typeof useWorkspaceMutation>;
  updated: () => void;
  setDraft: (url: string) => void;
}) {
  const { t, locale } = useI18n();
  const zh = locale === "zh-CN";
  const action = nextAction(row);
  const [answer, setAnswer] = useState("");
  const [category, setCategory] = useState<FeedbackCategory>("OTHER");
  const [dataset, setDataset] = useState("");
  const [version, setVersion] = useState("");
  const datasets = useWorkspaceData(auth => listDatasets(auth, { limit: 200 }), "inbox-datasets", { enabled: action === "import" });
  const versions = useWorkspaceData(auth => listDatasetVersions(auth, dataset), `inbox-versions:${dataset}`, { enabled: !!dataset });
  const { pending, error, run } = mutation;

  return <div className="form-stack" style={{ width: "100%", minWidth: 0 }}>
    {action === "correct" && <>
      <p className="state-hint">{zh ? "每个样本只能提交一次纠正。请去除个人信息，提交后标为需要改进并转人工审核。" :
        "One correction per sample. Remove personal details. Submitting marks the answer for improvement and sends it for review."}</p>
      <Select ariaLabel={t("feedback.category")} value={category} disabled={pending}
        options={FEEDBACK_CATEGORIES.map(value => ({ value, label: t(`feedback.categories.${value}`) }))}
        onChange={value => setCategory(value as FeedbackCategory)} />
      <label>{zh ? "纠正后的答案" : "Corrected answer"}
        <textarea value={answer} maxLength={16000} disabled={pending} onChange={event => setAnswer(event.target.value)} />
      </label>
      <button className="button button-primary" disabled={pending || !answer.trim()}
        onClick={() => void run(auth => sendCorrection(auth, row, category, answer), updated)}>
        {zh ? "转人工审核" : "Send for review"}
      </button>
    </>}
    {action === "review" && <>
      <p className="state-hint">{zh ? "请先在运行详情核对反馈和纠正内容，再作决定。" :
        "Verify the feedback and correction on the run page before deciding."}</p>
      <div className="clean-row-main">
        {(["APPROVED", "REJECTED"] as const).map(decision => <button key={decision}
          className="button button-ghost" disabled={pending}
          onClick={() => void run(auth => reviewCorrection(auth, row, decision), updated)}>
          {t(decision === "APPROVED" ? "feedback.approve" : "feedback.reject")}
        </button>)}
      </div>
    </>}
    {action === "import" && <>
      <p className="state-hint">{t("feedback.devHint")}</p>
      <label>{t("feedback.dataset")}
        <Select value={dataset} disabled={pending || datasets.loading} placeholder={t("feedback.choose")}
          onChange={value => { setDataset(value); setVersion(""); }}
          options={(datasets.data?.items ?? []).map(d => ({ value: d.id, label: d.name }))} />
      </label>
      {datasets.data && datasets.data.total > datasets.data.items.length && <p>{t("feedback.datasetLimit")}</p>}
      <label>{t("feedback.baseVersion")}
        <Select value={version} disabled={pending || !dataset || versions.loading} placeholder={t("feedback.choose")}
          onChange={setVersion} options={(versions.data ?? []).filter(v => v.dataset_id === dataset)
            .map(v => ({ value: v.id, label: `v${v.version_number} · ${v.status}` }))} />
      </label>
      {(datasets.loading || versions.loading) && <LoadingState />}
      {datasets.error && <ErrorState code={datasets.error.code} message={t("errors.requestFailed")} onRetry={datasets.reload} />}
      {versions.error && <ErrorState code={versions.error.code} message={t("errors.requestFailed")} onRetry={versions.reload} />}
      <button className="button button-primary" disabled={pending || !dataset || !version}
        onClick={() => void run(auth => importCorrection(auth, row, dataset, version), result => {
          setDraft(`/evaluations/datasets/${encodeURIComponent(result.dataset_id)}/versions/${encodeURIComponent(result.id)}`);
          updated();
        })}>{t("feedback.importToDev")}</button>
    </>}
    {error && <p role="alert" className="inline-error">
      {error.code === "FEEDBACK_DEV_ONLY" ? (zh ? "请选择非空的纯 DEV 基础版本。" : "Choose a non-empty base version containing only DEV items.")
        : error.code === "FEEDBACK_CORRECTION_REQUIRED" ? (zh ? "这条反馈没有人工纠正，无法导入。" : "This feedback has no human correction and cannot be imported.")
        : error.status === 409 ? (zh ? "记录已变化，请刷新后核对。" : "Record changed. Refresh and verify.")
        : t("errors.requestFailed")}
    </p>}
  </div>;
}
