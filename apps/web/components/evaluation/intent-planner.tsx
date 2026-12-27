"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { evidenceText, recipeKeys, recipeTitle } from "@/components/evaluation/profile-builder";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import { ApiError } from "@/lib/api/client";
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

function isTask(key: string) {
  return typeof key === "string" && (recipeKeys.includes(key) || Object.hasOwn(destinations, key));
}

function validatePlan(body: EvaluationGoal, value: EvaluationIntentPlan) {
  const source = "choice" in body ? "choice" : body.model_profile_id ? "model" : "local";
  if (value?.source !== source || !Array.isArray(value.options) || !value.options.every(isTask) ||
      ("choice" in body && value.task !== body.choice)) {
    throw new Error("Invalid planning response");
  }
  const { task, status, options, recipe, matches } = value;
  if (task === "CLARIFY") {
    const empty = source === "model" && status === "EMPTY_RESPONSE" && !options.length;
    if (recipe || matches || (status !== "CLARIFY" && !empty)) throw new Error("Invalid clarification");
    return;
  }
  if (status !== "OK" || !isTask(task) || options.length) throw new Error("Invalid task");
  if (recipe && (!recipeKeys.includes(task) || recipe.key !== task ||
      !["native", "collector"].includes(recipe.channel) || !Array.isArray(recipe.evidence))) {
    throw new Error("Invalid recipe");
  }
  if (matches && (recipe?.channel !== "native" || !Array.isArray(matches.datasets) ||
      !Array.isArray(matches.profiles))) throw new Error("Invalid matches");
}

function failureHint(code: string | undefined, usedModel: boolean, zh: boolean) {
  switch (code) {
    case "SESSION_REQUIRED": return zh ? "登录已失效，请重新登录。" : "Your session expired. Sign in again.";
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
  if (!connected || !workspaceId || !userId || !accessToken?.trim() || sessionId == null || permissionsFailed ||
      !["evaluation_manage", "agent_run", "workspace_read"].every(p => permissions?.includes(p))) return null;
  const scope = { workspaceId, userId, sessionId: String(sessionId) };
  return <Planner key={JSON.stringify([scope, permissions?.slice().sort()])} scope={scope} token={accessToken} />;
}

function Planner({ scope, token }: { scope: Scope; token: string }) {
  const zh = useI18n().locale === "zh-CN";
  const input = { workspaceId: scope.workspaceId, accessToken: token };
  const [goal, setGoal] = useState("");
  const [previous, setPrevious] = useState("");
  // Only the immediately displayed local result can be handed off as a pair.
  // Starting a new turn retires its older line.
  const [localContext, setLocalContext] = useState("");
  const [continuing, setContinuing] = useState(false);
  const line = goal.replace(/[\r\n\u2028\u2029]+/gu, " ").trim();
  const combined = previous && line ? previous + " — " + line : line;
  const length = Math.max(Array.from(combined).length, Array.from(combined.normalize("NFKC")).length);
  const [models, setModels] = useState<Choice[] | null>(null);
  const [model, setModel] = useState("");
  const [phase, setPhase] = useState<"models" | "planning" | null>(null);
  const [plan, setPlan] = useState<EvaluationIntentPlan | null>(null);
  const [error, setError] = useState("");
  const canHandOff = !model && !!(previous || line) && !error && plan?.status !== "EMPTY_RESPONSE";
  const request = useRef<AbortController | null>(null);
  const box = useRef<HTMLInputElement>(null);
  const confirm = useRef<HTMLButtonElement>(null);
  const composing = useRef(false);
  const examples = zh
    ? ["回答有依据吗，引用是否完整？", "客服有没有重复建单？", "面试追问是否深入项目？"]
    : ["Check answers and citations", "Find duplicate tickets", "Assess interview follow-ups"];

  function reset() {
    request.current?.abort();
    request.current = null;
    setPhase(null); setPlan(null); setError(""); setLocalContext("");
  }

  function exitModel() {
    reset(); setPrevious(""); setContinuing(false); setModel("");
    if (model && phase === "planning") setError(zh
      ? "已退出。已发出的模型请求仍可能计费。" : "Exited. A submitted request may still incur charges.");
  }

  function newChat() {
    exitModel(); setGoal(""); setModels(null); composing.current = false;
    box.current?.focus();
  }

  function changeModel(value: string) {
    if (value === model) return;
    exitModel();
    if (value && !model && previous) {
      // Keep the two lines independently removable, never flatten them into history.
      if (!line) setGoal(previous);
      setPrevious(line ? previous : localContext);
    }
    setModel(value);
    if (value) box.current?.focus();
  }

  function revise() {
    reset();
    if (!model && previous) {
      setGoal(previous);
      setPrevious(localContext);
    }
    box.current?.focus();
  }

  useEffect(() => {
    function clear() {
      request.current?.abort();
      request.current = null;
      composing.current = false;
      setPhase(null); setGoal(""); setPrevious(""); setLocalContext(""); setContinuing(false);
      setPlan(null); setError(""); setModel(""); setModels(null);
    }
    window.addEventListener("pagehide", clear);
    return () => {
      window.removeEventListener("pagehide", clear);
      request.current?.abort();
      request.current = null;
    };
  }, []);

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
      const choices = profiles.filter(p => p.enabled && p.workspace_id === scope.workspaceId &&
        active.has(p.provider_credential_id) && (p.capabilities?.max_context_tokens ?? 0) > 0)
        .map(p => ({ value: p.id, label: p.model + " · " + active.get(p.provider_credential_id) }));
      setModels(choices);
      if (canHandOff && choices.length === 1) {
        request.current = null;
        changeModel(choices[0].value);
      }
    } catch {
      if (request.current === controller) setError(zh ? "暂时无法读取模型。仍可在本地规划。" : "Models unavailable. You can still plan locally.");
    } finally {
      if (request.current === controller) { request.current = null; setPhase(null); }
    }
  }

  async function ask(choice?: string, example?: string) {
    if (request.current || (example && model) || (choice !== undefined && !isTask(choice)) ||
        (!choice && !example && (!line || length > 400))) return;
    const text = example || combined;
    const body: EvaluationGoal = choice ? { choice } : model
      ? { goal: text, model_profile_id: model, model_consent: true } : { goal: text };
    const controller = request.current = new AbortController();
    setPhase("planning"); setError(""); setPlan(null);
    try {
      const result = await planEvaluation(input, body, controller.signal);
      validatePlan(body, result);
      if (request.current === controller) {
        if (result.status === "EMPTY_RESPONSE") {
          setModel(""); setContinuing(false); setPrevious("");
        } else if (!choice) {
          // Only the last user line, never recursively include a composed request.
          setLocalContext(!model && !example ? previous : "");
          setPrevious(example || line);
          setGoal("");
          setContinuing(!!model);
        }
        setPlan(result);
      }
    } catch (err) {
      if (request.current !== controller) return;
      const code = err instanceof ApiError && err.status === 401 ? "SESSION_REQUIRED" : (err as { code?: string })?.code;
      setModel(""); setModels(null); setPrevious(""); setLocalContext(""); setContinuing(false);
      if (err instanceof ApiError && [401, 403].includes(err.status)) setGoal("");
      setError(failureHint(code, !!model && !choice, zh));
    } finally {
      if (request.current === controller) { request.current = null; setPhase(null); }
    }
  }

  return <section className="intent-panel" aria-labelledby="intent-title">
    <div className="intent-heading">
      <h2 id="intent-title"><svg aria-hidden="true" viewBox="0 0 24 24" width="23" height="23" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round">
        <path d="M10 4c1 6 2 7 8 8-6 1-7 2-8 8-1-6-2-7-8-8 6-1 7-2 8-8ZM19 1v6M16 4h6M19 16v5M16.5 18.5h5"/>
      </svg>{zh ? "想验证智能体的哪项能力？" : "What should your agent get right?"}</h2>
      {(model || previous || goal || plan || error || phase) && <button type="button" className="intent-switch" onClick={newChat}>
        {zh ? "新会话" : "New chat"}
      </button>}
    </div>
    <form autoComplete="off" onSubmit={event => {
      event.preventDefault();
      if (!composing.current) void ask();
    }}>
      {localContext && <div className="intent-context">
        <span>{zh ? "上一轮目标 · 交给模型时一并带入" : "Previous goal included in the model draft"}</span>
        <button type="button" className="intent-switch" disabled={!!phase} onClick={() => {
          reset(); setGoal(previous); setPrevious(""); box.current?.focus();
        }}>{zh ? "移除上一轮" : "Remove previous goal"}</button>
        <bdi>{localContext}</bdi>
      </div>}
      {previous && <div className="intent-context" id="intent-context">
        <span>{localContext ? (zh ? "当前目标" : "Current goal") :
          (zh ? "随本轮发送的上一轮目标" : "Previous goal included with this request")}</span>
        <button type="button" className="intent-switch" disabled={!!phase} onClick={() => {
          reset(); setPrevious(localContext); box.current?.focus();
        }}>{zh ? "移除" : "Remove"}</button>
        <bdi>{previous}</bdi>
      </div>}
      <div className="intent-controls">
        {!models || (canHandOff && models.length === 1) ? <button type="button" className="intent-switch"
          onClick={models ? () => changeModel(models[0].value) : showModels} disabled={!!phase}>
          {phase === "models" ? (zh ? "读取中…" : "Loading…") : canHandOff
            ? (zh ? "交给模型规划" : "Review with a model")
            : (zh ? "本地规划 · 选择模型 ⌄" : "Local · Choose a model ⌄")}
        </button> : models.length
          ? <Select ariaLabel={zh ? "规划方式" : "Planner"} value={model} disabled={!!phase}
              options={[{ value: "", label: canHandOff ? (zh ? "选择模型接手" : "Choose a model to continue") : (zh ? "本地规划" : "Local") }, ...models]}
              onChange={changeModel} />
          : <span>{zh ? "本地规划 · 暂无可用模型" : "Local · No models available"}</span>}
        {model && <button type="button" className="intent-switch" onClick={exitModel}>
          {zh ? "切回本地" : "Switch to local"}</button>}
        <span id="intent-notice" className={model ? "intent-fees" : undefined} aria-live="polite">{model
          ? continuing
            ? (zh ? "本会话沿用所选模型，每次发送目标都可能计费。请勿填写隐私信息。" : "This chat keeps your model. Each goal you send may incur charges. Omit personal data.")
            : (zh ? "待确认，可编辑。确认后本会话沿用此模型，每次发送都可能计费。请勿填写隐私信息。" : "Edit before confirming. This chat will use this model. Each send may incur charges. Omit personal data.")
          : canHandOff && models?.length !== 0
            ? (zh ? "选好模型后可编辑原话，确认前不会发给模型或计费。" : "Edit your goal before confirming. No model call or charge until you agree.")
            : (zh ? "不调用模型，仅匹配开发数据，不启动实验。" : "No model calls. Preview development data without starting a run.")}</span>
      </div>
      <div className="intent-line">
        <div className="intent-draft">
          <input ref={box} value={goal} readOnly={phase === "planning"} aria-invalid={length > 400}
            aria-describedby={previous ? "intent-context intent-notice" : "intent-notice"} aria-label={zh ? "评测目标" : "Evaluation goal"}
            placeholder={previous ? (zh ? "补充条件或改写目标…" : "Clarify or revise your goal…") : (zh ? "例如，工单被驳回后，助手还会执行吗？" : "Does the agent stop when approval is denied?")}
            onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }}
            onKeyDown={e => {
              if (e.key !== "Enter") return;
              if (e.nativeEvent.isComposing || e.keyCode === 229 || e.repeat) e.preventDefault();
              else if (model && !continuing) {
                e.preventDefault();
                confirm.current?.focus();
              }
            }}
            onChange={e => { reset(); setGoal(e.target.value); }} />
          {goal && <button type="button" className="intent-clear" disabled={phase === "planning"}
            aria-label={zh ? "清空当前目标" : "Clear current goal"} onClick={() => {
              reset(); setGoal(""); box.current?.focus();
            }}><span aria-hidden="true">×</span></button>}
        </div>
        <button ref={confirm} type="submit" aria-describedby="intent-notice" disabled={!!phase || !line || length > 400}
          onKeyDown={e => { if (e.key === "Enter" && e.repeat) e.preventDefault(); }}>
          {phase === "planning" ? (zh ? "规划中…" : "Planning…") : model
            ? continuing ? (zh ? "用模型规划" : "Plan with model") : (zh ? "同意并用模型规划" : "Agree and plan with model")
            : (zh ? "生成计划" : "Plan")}
          <span aria-hidden="true">→</span>
        </button>
      </div>
      {length > 400 && <p role="alert">{zh ? "合计最多 400 字，请缩短目标或移除上一轮。" : "Limit the combined goal to 400 characters. Shorten it or remove the previous goal."} ({length}/400)</p>}
    </form>
    {!plan && !phase && !goal && !previous && !error && <div className="intent-examples">
      {examples.map(example => <button key={example} type="button" onClick={() => {
        setGoal(example);
        if (!model) void ask(undefined, example); else box.current?.focus();
      }}>{example}</button>)}
    </div>}
    {error && <p role="alert">{error}</p>}
    <div aria-live="polite" aria-busy={!!phase}>
      {plan && <Recommendation scope={scope} plan={plan} zh={zh} choose={k => void ask(k)} revise={revise} />}
    </div>
  </section>;
}

function Recommendation({ scope, plan, zh, choose, revise }: {
  scope: Scope; plan: EvaluationIntentPlan; zh: boolean; choose: (key: string) => void; revise: () => void;
}) {
  const router = useRouter();
  const opening = useRef(false);
  const { recipe, matches, task, meter } = plan;
  const [dataId, setDataId] = useState(matches && !matches.datasets_more && matches.datasets.length === 1 ? matches.datasets[0].id : "");
  const [profileId, setProfileId] = useState(matches && !matches.profiles_more && matches.profiles.length === 1 ? matches.profiles[0].id : "");
  const data = matches?.datasets.find(item => item.id === dataId);
  const profile = matches?.profiles.find(item => item.id === profileId);
  const name = title(task, zh);
  const alternatives = [...recipeKeys, ...Object.keys(destinations)].filter(k => k !== task);
  const dest = Object.hasOwn(destinations, task) ? destinations[task][2] : null;
  const recipeUrl = "/evaluations/platform?recipe=" + encodeURIComponent(task);
  const options = (rows: EvaluationMatch[]) => rows.map(r => ({ label: r.name + " · v" + r.version, value: r.id }));

  function open() {
    if (opening.current || !profile || !data || !recipe || recipe.key !== task || recipe.channel !== "native") return;
    opening.current = true;
    rememberEvaluationHandoff(scope, {
      recipe: task, name: name + " · " + data.name.slice(0, 40) + " v" + data.version,
      datasetId: data.dataset_id, versionId: data.id, profileVersionId: profile.id,
      checkTurns: task === "INTERACTIVE_TURNS",
    });
    router.push("/evaluations/experiments");
  }

  return <section className="intent-result">
    <header>
      <div className="intent-next">
        <h3>{task === "CLARIFY" ? (zh ? "你最关心哪种结果？" : "Which outcome matters most?") : name}</h3>
        {dest && <Link prefetch={false} href={"/evaluations/" + dest}>
          {dest === "experiments" ? (zh ? "查看已有实验结果" : "View existing results")
            : (zh ? "打开" + name : "Open " + name)} →</Link>}
        {recipe && <Link prefetch={false} href={recipeUrl}>
          {recipe.channel === "collector" ? (zh ? "查看证据要求" : "Check evidence requirements")
            : (zh ? "打开评分配方" : "Open scoring template")} →</Link>}
      </div>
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
      {plan.options.map(key => Object.hasOwn(destinations, key)
        ? <Link key={key} prefetch={false} href={"/evaluations/" + destinations[key][2]}>
            {title(key, zh)}{destinations[key][2] === "experiments" && key !== "RESULTS" &&
              (zh ? " · 已有实验" : " · Existing experiments")} →</Link>
        : <button key={key} type="button" onClick={() => choose(key)}>{title(key, zh)}</button>)}
    </div> : <p>{zh ? "请补充一个可以观察的结果，例如是否引错资料、重复建单或漏掉审批。" : "Describe one observable outcome, such as citations, duplicate tickets or missed approvals."}</p>)}
    {recipe && <ul>{recipe.evidence.map(k => <li key={k}>{evidenceText(k, zh)}</li>)}</ul>}
    {recipe?.channel === "native" && matches && <>
      <div className="intent-pair">
        {matches.datasets.length ? <div><strong>{zh ? "开发数据" : "Development data"}</strong>
          <Select ariaLabel={zh ? "开发数据" : "Development data"} value={dataId} options={options(matches.datasets)}
            placeholder={zh ? "选择数据版本" : "Choose a version"} onChange={setDataId} /></div>
          : <Link prefetch={false} href="/evaluations/datasets">{zh ? "准备匹配的开发数据 →" : "Prepare development data →"}</Link>}
        {matches.profiles.length ? <div><strong>{zh ? "评分档案" : "Scoring profile"}</strong>
          <Select ariaLabel={zh ? "评分档案" : "Scoring profile"} value={profileId} options={options(matches.profiles)}
            placeholder={zh ? "选择评分版本" : "Choose a profile"} onChange={setProfileId} /></div>
          : <span>{zh ? "暂无匹配档案，可打开评分配方准备草稿。" : "No matching profile. Open the template to prepare a draft."}</span>}
      </div>
      {(matches.datasets_more || matches.profiles_more) && <p>{zh ? "每类仅展示最近 6 个匹配版本。" : "Showing the latest six matches per list."}
        {" "}<Link prefetch={false} href="/evaluations/experiments">{zh ? "手动选择" : "Select manually"}</Link></p>}
      {!!matches.datasets.length && !!matches.profiles.length && <footer>
        <span>{zh ? "下一步核对实验设置，确认后再创建。" : "Review the settings before creating an experiment."}</span>
        <button type="button" className="button button-primary" disabled={!data || !profile} onClick={open}>
          {zh ? "带入开发实验 →" : "Open experiment draft →"}</button>
      </footer>}
    </>}
    {recipe?.channel === "collector" && <p>{zh ? "需要专用采集器提供实际业务结果。" : "This task needs an outcome collector."}</p>}
    {dest === "experiments" && task !== "RESULTS" && <p>{zh ? "打开已有实验，检查对应渠道的回执和缺失项。" : "Inspect channel receipts and missing results in an existing experiment."}</p>}
    {meter && <small>{zh ? "模型用量" : "Model usage"} · {meter.input_tokens ?? "—"} / {meter.output_tokens ?? "—"} tokens · {meter.amount && meter.currency
      ? (zh ? "预估 " : "Estimate ") + meter.amount + " " + meter.currency : (zh ? "暂无价格" : "Cost unknown")}</small>}
  </section>;
}
