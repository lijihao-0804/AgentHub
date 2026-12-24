"use client";

import { useLayoutEffect, useRef, useState } from "react";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";
import {
  canImport, createBatch, maxImportBytes, previewBatch, readBatch, type ImportPreview,
} from "@/lib/api/calibration-import";

type Props = { onCreated: () => Promise<void> };
type Phase = "idle" | "selected" | "reading" | "checking" | "ready" | "creating" |
  "size" | "invalid" | "duplicate" | "failed" | "expired" | "unknown" | "created";

export default function CalibrationImport({ onCreated }: Props) {
  const auth = useFrontendSession();
  if (!canImport(auth)) return null;
  const key = JSON.stringify([auth.workspaceId, auth.userId, auth.sessionId, auth.permissions]);
  return <ImportDrawer key={key} onCreated={onCreated} />;
}

function ImportDrawer({ onCreated }: Props) {
  const auth = useFrontendSession();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [phase, setPhase] = useState<Phase>("idle");
  const [authorized, setAuthorized] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const drawer = useRef<HTMLDetailsElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const file = useRef<File | null>(null);
  const checked = useRef<Awaited<ReturnType<typeof readBatch>> | null>(null);
  const active = useRef<AbortController | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const expires = useRef(0);
  const generation = useRef(0);
  const selection = generation.current;
  const busy = phase === "reading" || phase === "checking" || phase === "creating";

  function dispose() {
    generation.current++;
    active.current?.abort();
    active.current = null;
    checked.current = null;
    file.current = null;
    if (picker.current) picker.current.value = "";
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = null;
    expires.current = 0;
  }

  function reset(next: Phase) {
    dispose();
    setAuthorized(false);
    setConfirmed(false);
    setPreview(null);
    setPhase(next);
  }

  useLayoutEffect(() => {
    const leave = () => reset("idle");
    window.addEventListener("pagehide", leave);
    return () => {
      dispose();
      window.removeEventListener("pagehide", leave);
    };
  }, []);

  function select(selected?: File) {
    reset("idle");
    if (!selected || !drawer.current?.open) return;
    if (!selected.size || selected.size > maxImportBytes) return setPhase("size");
    file.current = selected;
    setPhase("selected");
  }

  async function check() {
    if (selection !== generation.current || !file.current || !authorized ||
      !canImport(auth) || !drawer.current?.open || active.current) return;
    const request = new AbortController();
    active.current = request;
    setPhase("reading");
    let parsed = false;
    try {
      const batch = await readBatch(file.current, auth.userId, request.signal);
      if (request.signal.aborted || !drawer.current?.open) return;
      file.current = null;
      parsed = true;
      setPhase("checking");
      const result = await previewBatch(auth, batch, request.signal);
      if (request.signal.aborted || !drawer.current?.open) return;
      const now = Date.now();
      if (batch.expires <= now) return reset("expired");
      checked.current = batch;
      expires.current = Math.min(batch.expires, now + 15 * 60_000);
      timer.current = setTimeout(() => reset("expired"), expires.current - now);
      setPreview(result);
      setPhase("ready");
    } catch (error) {
      if (request.signal.aborted) return;
      const duplicate = error instanceof Error && error.message === "duplicate";
      reset(parsed ? "failed" : duplicate ? "duplicate" : "invalid");
    } finally {
      if (active.current === request) active.current = null;
    }
  }

  async function create() {
    if (selection !== generation.current || !checked.current || !confirmed || !authorized || phase !== "ready" ||
      !drawer.current?.open || !canImport(auth) || active.current) return;
    if (Date.now() >= expires.current) return reset("expired");
    const batch = checked.current;
    dispose();
    const request = new AbortController();
    active.current = request;
    setPhase("creating");
    setPreview(null);
    setConfirmed(false);
    try {
      await createBatch(auth, batch, request.signal);
    } catch {
      if (!request.signal.aborted) reset("unknown");
      return;
    }
    if (!request.signal.aborted && drawer.current?.open) {
      reset("created");
      await onCreated();
    }
  }

  const messages: Record<Phase, string> = {
    idle: "",
    selected: zh ? "已选择文件，尚未发送。" : "File selected. Nothing sent yet.",
    reading: zh ? "正在本地检查格式…" : "Checking format locally…",
    checking: zh ? "正在当前工作区预检…" : "Checking in this workspace…",
    ready: zh ? "预检完成，尚未创建。请在 15 分钟内且交票截止前确认，收起后需重新预检。" :
      "Preview ready. No batch created yet. Confirm within 15 minutes and before voting closes. Closing clears the preview.",
    creating: zh ? "正在创建。若中途关闭，请先刷新列表核对结果。" :
      "Creating. If interrupted, refresh the list to check the outcome.",
    size: zh ? "请选择非空且不超过 8 MiB 的 JSON 文件。" : "Choose a nonempty JSON file up to 8 MiB.",
    duplicate: zh ? "文件未发送。JSON 中有重复字段，请去重后重新选择。" :
      "File not sent. Remove duplicate JSON fields and select the file again.",
    invalid: zh ? "文件未发送。请核对 JSON 格式、预测来源、三名独立评者、截止时间和样本字段。" :
      "File not sent. Check JSON format, prediction origin, three independent reviewers, deadline and sample fields.",
    failed: zh ? "预检未确认。请核对预测来源、权限、量表、评审席位及题族后重新选文件。" :
      "Preview unconfirmed. Check prediction origin, access, rubric, reviewers and families before selecting again.",
    expired: zh ? "预检已失效，请重新选择文件。" : "Preview expired. Select the file again.",
    unknown: zh ? "创建结果未确认，未自动重试。请先刷新校准记录核对，避免重复创建。" :
      "Creation unconfirmed. No automatic retry. Refresh calibration records before any new submission.",
    created: zh ? "已创建指定小组校准批次。" : "Assigned calibration batch created.",
  };
  const routeNotice: Record<ImportPreview["route"], string> = {
    SIGNED_OFFLINE_V2: zh
      ? "当前工作区已核验预测来源，仅确认受信签发方提交了本批预测。仍须核实评者身份、独立性和业务资质，并核对裁判绑定与严格发布证据。到期须新建批次。"
      : "Prediction origin verified in this workspace. This confirms only that a trusted issuer submitted this batch. Verify reviewer identities, independence and domain qualifications separately. Check judge binding and strict release evidence. Create a new batch at expiry.",
    OFFLINE_V2_FORMAT: zh
      ? "离线 v2 格式的预测来源未经认证，仅宜演练，不能用作指定小组严格发布的证据。到期须新建批次。"
      : "Offline v2 format with unverified prediction origin. For rehearsal only. Ineligible as evidence for strict assigned-panel release. Create a new batch at expiry.",
    BOUND_WORKER: zh ? "已绑定复查执行器，调度状态未知。当前不能作为必需 v2 裁判的发布证据。" :
      "Recheck worker bound. Scheduling unknown. Currently ineligible as release evidence for a required v2 judge.",
    OTHER_FORMAT: zh ? "其他格式。当前不能作为必需 v2 裁判的发布证据。" :
      "Other format. Currently ineligible as release evidence for a required v2 judge.",
  };
  return (
    <details ref={drawer} className="technical-details" onToggle={e => {
      if (!e.currentTarget.open) reset("idle");
    }}>
      <summary>{zh ? "导入指定小组校准" : "Import assigned calibration batch"}</summary>
      <div className="calibration-ballot">
        <p className="state-hint">{zh ?
          "仅使用已授权、去标识的材料。请在平台外核实两名初审和一名仲裁均为独立的真实业务专家。平台不核验专家资质。" :
          "Use authorized, de-identified material only. Independently verify two reviewers and an adjudicator as distinct domain experts. The platform does not verify qualifications."}</p>
        <div className="state-hint">{zh ?
          "文件须包含 assigned_panel 和 opaque_keys=true。共 2–500 题，至少 2 题留出，每题需有题族和参考答案。可附签发方提供的 prediction_origin，预检时由当前工作区核验。" :
          "Include assigned_panel and opaque_keys=true. Provide 2–500 items with at least two in HOLDOUT and a family and reference for every item. Optionally include the issuer’s prediction_origin for verification in this workspace during preview."}</div>
        <div className="ballot-actions">
          <input ref={picker} type="file" hidden accept=".json,application/json" disabled={busy}
            onChange={e => select(e.currentTarget.files?.[0])} />
          <button type="button" disabled={busy} onClick={() => { reset("idle"); picker.current?.click(); }}>
            {zh ? "选择校准文件" : "Choose batch file"}
          </button>
          <span className="state-hint">CalibrationSet JSON · UTF-8 · ≤ 8 MiB</span>
          {(phase === "selected" || preview) && <button type="button" onClick={() => reset("idle")}>
            {zh ? "清除" : "Clear"}
          </button>}
        </div>
        <div role="status">{messages[phase]}</div>
        {phase === "selected" && <>
          <label><input type="checkbox" checked={authorized} onChange={e => setAuthorized(e.currentTarget.checked)} />{" "}
            {zh ? "我已核实材料授权、去标识和专家独立性，同意将文件发送至当前工作区预检。" :
              "I verified authorization, de-identification and reviewer independence and approve sending this file to the current workspace for preview."}</label>
          <div className="ballot-actions"><button type="button" disabled={!authorized} onClick={check}>
            {zh ? "预检文件" : "Preview batch"}
          </button></div>
        </>}
        {preview && <>
          <div className="ballot-rubric">
            <strong>{zh
              ? `共 ${preview.sample_count} 题，留出 ${preview.holdout_count} 题，覆盖 ${preview.holdout_families} 个留出题族`
              : `${preview.sample_count} items · ${preview.holdout_count} holdout items · ${preview.holdout_families} holdout families`}</strong>
            <div>{zh ? "交票截止 " : "Voting deadline "}
              {new Date(preview.expires_at).toLocaleString(locale, { timeZoneName: "short" })}</div>
          </div>
          <div>{zh ?
            "含拒绝样本的独立题族至少需要 HIGH 59 个、CRITICAL 149 个。留出题族数只代表上限，预检不判定校准或发布通过。" :
            "HIGH needs at least 59 independent families with rejections and CRITICAL needs 149. Holdout families are an upper bound. Preview cannot approve calibration or release."}
            {preview.holdout_families < preview.minimum_negative_families.HIGH
              ? <strong>{zh ? "本批题族数不足以满足任一门槛。" : " Too few families for either threshold."}</strong>
              : preview.holdout_families < preview.minimum_negative_families.CRITICAL &&
                <strong>{zh ? "本批题族数不足以满足 CRITICAL 门槛。" : " Too few families for CRITICAL."}</strong>}
          </div>
          <div>{routeNotice[preview.route]}</div>
          <label><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.currentTarget.checked)} />{" "}
            {zh ? "我已核对预检结果，确认以同一份材料在当前工作区创建批次。" :
              "I reviewed the preview and confirm creation with this exact file in the current workspace."}</label>
          <div className="ballot-actions"><button type="button" disabled={!confirmed} onClick={create}>
            {zh ? "创建校准批次" : "Create calibration batch"}
          </button></div>
        </>}
      </div>
    </details>
  );
}
