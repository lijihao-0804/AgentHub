"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { evidenceText, recipeKeys, recipeTitle } from "@/components/evaluation/profile-builder";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import { planEvaluation, type EvaluationGoal, type EvaluationIntentPlan, type EvaluationMatch } from "@/lib/api/evaluation";
import { listModelProfiles, listProviderCredentials } from "@/lib/api/models";
import { rememberEvaluationHandoff } from "@/lib/evaluation-intent-handoff";

type Scope = { workspaceId: string; userId: string; sessionId: string };
type Choice = { value: string; label: string };
const destinations: Record<string, [string, string, string]> = {
  VOICE: ["语音体验", "Voice", "voice"],
  GATEWAY: ["模型网关比较", "Model comparison", "gateway-comparison"],
  INTERVIEW_SEQUENCE: ["面试追问", "Interview follow-ups", "experiments"],
  INTERACTIVE_UI: ["动态界面", "Interactive UI", "experiments"],
  COACH: ["文字教练", "Text coaching", "experiments"],
  RESULTS: ["实验结果", "Results", "experiments"],
};

function title(key: string, zh: boolean) {
  return Object.hasOwn(destinations, key) ? destinations[key][zh ? 0 : 1] : recipeTitle(key, zh);
}

function failureHint(code: string | undefined, usedModel: boolean, zh: boolean) {
  switch (code) {
    case "FORBIDDEN": return zh ? "权限已变化，请刷新后重试。" : "Access changed. Refresh to continue.";
    case "EVALUATION_PLANNER_MODEL_CHANGED":
      return zh ? "模型配置已变化，请重新选择。" : "The model configuration changed. Select a model again.";
    case "RATE_LIMITED": case "WORKSPACE_COST_LIMIT": case "WORKSPACE_QUOTA_UNAVAILABLE":
      return zh ? "模型额度不足或暂时不可用，已切回本地规划。" : "Model quota unavailable. Local planning selected.";
    case "EVALUATION_PLANNER_INPUT_TOO_LONG":
      return zh ? "目标超出所选模型的上下文限制，请缩短后重试。" : "Shorten the goal to fit the model context.";
    case "UNKNOWN_OUTCOME":
      return zh ? "模型调用结果未知，可能已计费。请先核账，已切回本地规划。" : "Outcome unknown. Check usage before another model call. Local planning selected.";
  }
  if (usedModel) return zh ? "模型规划未完成，可能已计费。已切回本地规划。" : "Model request incomplete. Charges may apply. Local planning selected.";
  return zh ? "未能生成计划。请只写评测目标，去掉个人信息或敏感内容后重试。" : "Try a short goal without personal details or credentials.";
}

export default function IntentPlanner() {
  const { workspaceId, userId, sessionId, connected, permissions, permissionsFailed, accessToken } = useFrontendSession();
  if (!connected || !workspaceId || !userId || permissionsFailed ||
      !["evaluation_manage", "agent_run", "workspace_read"].every(p => permissions?.includes(p))) return null;
  const scope = { workspaceId, userId, sessionId: String(sessionId) };
  return <Planner key={JSON.stringify([scope, permissions?.slice().sort()])} scope={scope} token={accessToken} />;
}

function Planner({ scope, token }: { scope: Scope; token: string }) {
  const zh = useI18n().locale === "zh-CN";
  const input = { workspaceId: scope.workspaceId, accessToken: token };
  const [goal, setGoal] = useState("");
  const [models, setModels] = useState<Choice[] | null>(null);
  const [model, setModel] = useState("");
  const [phase, setPhase] = useState<"models" | "planning" | null>(null);
  const [plan, setPlan] = useState<EvaluationIntentPlan | null>(null);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const box = useRef<HTMLInputElement>(null);
  const composing = useRef(false);
  const examples = zh
    ? ["回答有依据吗，引用是否完整？", "客服有没有重复建单？", "面试追问是否深入项目？"]
    : ["Check answers and citations", "Find duplicate tickets", "Assess interview follow-ups"];

  useEffect(() => {
    function clear() {
      request.current?.abort();
      request.current = null;
      setPhase(null); setGoal(""); setPlan(null); setError(""); setModel(""); setModels(null);
    }
    window.addEventListener("pagehide", clear);
    return () => {
      window.removeEventListener("pagehide", clear);
      request.current?.abort();
      request.current = null;
    };
  }, []);

  function reset() {
    request.current?.abort();
    request.current = null;
    setPhase(null); setPlan(null); setError("");
  }

  async function showModels() {
    if (request.current) return;
    const controller = request.current = new AbortController();
    setPhase("models"); setError("");
    try {
      const [profiles, credentials] = await Promise.all([
        listModelProfiles({ ...input, signal: controller.signal }),
        listProviderCredentials({ ...input, signal: controller.signal }),
      ]);
      if (request.current !== controller) return;
      const active = new Map(credentials.filter(c => c.enabled && c.workspace_id === scope.workspaceId).map(c => [c.id, c.name]));
      setModels(profiles.filter(p => p.enabled && p.workspace_id === scope.workspaceId &&
        active.has(p.provider_credential_id) && (p.capabilities?.max_context_tokens ?? 0) > 0)
        .map(p => ({ value: p.id, label: p.model + " · " + active.get(p.provider_credential_id) })));
    } catch {
      if (request.current === controller) setError(zh ? "暂时无法读取模型。仍可在本地规划。" : "Models unavailable. You can still plan locally.");
    } finally {
      if (request.current === controller) { request.current = null; setPhase(null); }
    }
  }

  async function ask(text: string, choice?: string) {
    if (request.current || (!choice && !text.trim())) return;
    const body: EvaluationGoal = choice ? { choice } : model
      ? { goal: text.trim(), model_profile_id: model, model_consent: true } : { goal: text.trim() };
    const controller = request.current = new AbortController();
    setPhase("planning"); setError(""); setPlan(null);
    try {
      const result = await planEvaluation(input, body, controller.signal);
      if (request.current === controller) {
        if (result.status === "EMPTY_RESPONSE") setModel("");
        setPlan(result);
      }
    } catch (err) {
      if (request.current !== controller) return;
      const code = (err as { code?: string })?.code;
      if (model && !choice) {
        setModel("");
        setModels(null);
      }
      setError(failureHint(code, !!model && !choice, zh));
    } finally {
      if (request.current === controller) { request.current = null; setPhase(null); }
    }
  }

  return <section className="intent-panel" aria-labelledby="intent-title">
    <h2 id="intent-title"><svg aria-hidden="true" viewBox="0 0 24 24" width="23" height="23" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round">
      <path d="M10 4c1 6 2 7 8 8-6 1-7 2-8 8-1-6-2-7-8-8 6-1 7-2 8-8ZM19 1v6M16 4h6M19 16v5M16.5 18.5h5"/>
    </svg>{zh ? "想验证智能体的哪项能力？" : "What should your agent get right?"}</h2>
    <form autoComplete="off" onSubmit={event => {
      event.preventDefault();
      if (!composing.current) void ask(goal);
    }}>
      <div className="intent-line">
        <input ref={box} value={goal} readOnly={!!model && phase === "planning"} maxLength={400} aria-label={zh ? "评测目标" : "Evaluation goal"}
          placeholder={zh ? "例如，工单被驳回后，助手还会执行吗？" : "Does the agent stop when approval is denied?"}
          onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }}
          onKeyDown={e => { if (e.key === "Enter" && (e.nativeEvent.isComposing || e.keyCode === 229)) e.preventDefault(); }}
          onChange={e => { reset(); setGoal(e.target.value); }} />
        <button type="submit" disabled={!!phase || !goal.trim()}>
          {phase === "planning" ? (zh ? "规划中…" : "Planning…") : model ? (zh ? "用模型规划" : "Plan with model") : (zh ? "生成计划" : "Plan")}
          <span aria-hidden="true">→</span>
        </button>
      </div>
      <div className="intent-controls">
        {!models ? <button type="button" className="intent-switch" onClick={showModels} disabled={!!phase}>
          {phase === "models" ? (zh ? "读取中…" : "Loading…") : (zh ? "本地规划 · 选择模型 ⌄" : "Local · Choose a model ⌄")}
        </button> : models.length
          ? <Select ariaLabel={zh ? "规划方式" : "Planner"} value={model} disabled={!!phase}
              options={[{ value: "", label: zh ? "本地规划" : "Local" }, ...models]}
              onChange={value => { reset(); setModel(value); }} />
          : <span>{zh ? "本地规划 · 暂无可用模型" : "Local · No models available"}</span>}
        <span>{model
          ? (zh ? "仅将目标发给所选模型，可能计费。请勿填写隐私信息。" : "Only your goal goes to the model. Fees may apply. Omit personal data.")
          : (zh ? "不调用模型，仅匹配开发数据，不启动实验。" : "No model calls. Preview development data without starting a run.")}</span>
      </div>
    </form>
    {!plan && !phase && !goal && !error && <div className="intent-examples">
      {examples.map(example => <button key={example} type="button" onClick={() => {
        setGoal(example);
        if (!model) void ask(example); else box.current?.focus();
      }}>{example}</button>)}
    </div>}
    {error && <p role="alert">{error}</p>}
    <div aria-live="polite" aria-busy={!!phase}>
      {plan && <Recommendation scope={scope} plan={plan} zh={zh} choose={k => void ask("", k)}
        revise={() => { reset(); box.current?.focus(); box.current?.select(); }} />}
    </div>
  </section>;
}

function Recommendation({ scope, plan, zh, choose, revise }: {
  scope: Scope; plan: EvaluationIntentPlan; zh: boolean; choose: (key: string) => void; revise: () => void;
}) {
  const router = useRouter();
  const { recipe, matches, task, meter } = plan;
  const [dataId, setDataId] = useState(matches && !matches.datasets_more && matches.datasets.length === 1 ? matches.datasets[0].id : "");
  const [profileId, setProfileId] = useState(matches && !matches.profiles_more && matches.profiles.length === 1 ? matches.profiles[0].id : "");
  const data = matches?.datasets.find(item => item.id === dataId);
  const profile = matches?.profiles.find(item => item.id === profileId);
  const name = title(task, zh);
  const alternatives = [...recipeKeys, ...Object.keys(destinations)].filter(k => k !== task);
  const dest = Object.hasOwn(destinations, task) ? destinations[task][2] : null;
  const options = (rows: EvaluationMatch[]) => rows.map(r => ({ label: r.name + " · v" + r.version, value: r.id }));

  function open() {
    if (!profile || !data || !recipe || recipe.key !== task || recipe.channel !== "native") return;
    rememberEvaluationHandoff(scope, {
      recipe: task, name: name + " · " + data.name.slice(0, 40) + " v" + data.version,
      datasetId: data.dataset_id, versionId: data.id, profileVersionId: profile.id,
      checkTurns: task === "INTERACTIVE_TURNS",
    });
    router.push("/evaluations/experiments");
  }

  return <section className="intent-result">
    <header>
      <h3>{task === "CLARIFY" ? (zh ? "你最关心哪种结果？" : "Which outcome matters most?") : name}</h3>
      <div className="intent-adjust">
        <Select ariaLabel={zh ? "更换评测目标" : "Change evaluation task"}
          placeholder={zh ? "选择其他目标" : "Choose another task"}
          value="" onChange={choose} options={alternatives.map(key => ({ value: key, label: title(key, zh) }))} />
        <button type="button" className="intent-switch" onClick={revise}>{zh ? "改写" : "Edit goal"}</button>
      </div>
    </header>
    {plan.status === "EMPTY_RESPONSE" && <p role="status">{zh
      ? "模型没有返回有效文字，可能已计费。已切回本地规划，你可以直接选择目标。"
      : "No text returned. Charges may apply. Local planning selected. Choose a task below."}</p>}
    {task === "CLARIFY" && (plan.options.length ? <div className="intent-examples">
      {plan.options.map(key => <button key={key} type="button" onClick={() => choose(key)}>{title(key, zh)}</button>)}
    </div> : <p>{zh ? "请补充一个可以观察的结果，例如是否引错资料、重复建单或漏掉审批。" : "Describe one observable outcome, such as citations, duplicate tickets or missed approvals."}</p>)}
    {recipe && <ul>{recipe.evidence.map(k => <li key={k}>{evidenceText(k, zh)}</li>)}</ul>}
    {recipe?.channel === "native" && matches && <>
      <div className="intent-pair">
        {matches.datasets.length ? <div><strong>{zh ? "开发数据" : "Development data"}</strong>
          <Select ariaLabel={zh ? "开发数据" : "Development data"} value={dataId} options={options(matches.datasets)}
            placeholder={zh ? "选择数据版本" : "Choose a version"} onChange={setDataId} /></div>
          : <Link href="/evaluations/datasets">{zh ? "准备匹配的开发数据 →" : "Prepare development data →"}</Link>}
        {matches.profiles.length ? <div><strong>{zh ? "评分档案" : "Scoring profile"}</strong>
          <Select ariaLabel={zh ? "评分档案" : "Scoring profile"} value={profileId} options={options(matches.profiles)}
            placeholder={zh ? "选择评分版本" : "Choose a profile"} onChange={setProfileId} /></div>
          : <Link href={"/evaluations/platform?recipe=" + encodeURIComponent(task)}>{zh ? "按推荐创建评分档案 →" : "Set up a scoring profile →"}</Link>}
      </div>
      {(matches.datasets_more || matches.profiles_more) && <p>{zh ? "每类仅展示最近 6 个匹配版本。" : "Showing the latest six matches per list."}
        {" "}<Link href="/evaluations/experiments">{zh ? "手动选择" : "Select manually"}</Link></p>}
      {!!matches.datasets.length && !!matches.profiles.length && <footer>
        <span>{zh ? "下一步核对实验设置，确认后再创建。" : "Review the settings before creating an experiment."}</span>
        <button type="button" className="button button-primary" disabled={!data || !profile} onClick={open}>
          {zh ? "带入开发实验 →" : "Open experiment draft →"}</button>
      </footer>}
    </>}
    {recipe?.channel === "collector" && <p>{zh ? "需要专用采集器提供实际业务结果。" : "This task needs an outcome collector."}{" "}
      <Link href={"/evaluations/platform?recipe=" + encodeURIComponent(task)}>{zh ? "查看证据要求 →" : "Check evidence requirements →"}</Link></p>}
    {dest && <p>{dest === "experiments" && task !== "RESULTS" && (zh ? "打开已有实验，检查对应渠道的回执和缺失项。" : "Inspect channel receipts and missing results in an existing experiment. ")}
      <Link href={"/evaluations/" + dest}>{dest === "experiments" ? (zh ? "查看实验 →" : "View experiments →") : (zh ? "打开评测页 →" : "Open evaluations →")}</Link></p>}
    {meter && <small>{zh ? "模型用量" : "Model usage"} · {meter.input_tokens ?? "—"} / {meter.output_tokens ?? "—"} tokens · {meter.amount && meter.currency
      ? (zh ? "预估 " : "Estimate ") + meter.amount + " " + meter.currency : (zh ? "暂无价格" : "Cost unknown")}</small>}
  </section>;
}
