"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";

import Select from "@/components/ui/select";
import { createProfileFromTemplate, listProfileRecipes, type EvaluationProfileRecipe } from "@/lib/api/evaluation";
import { toApiError } from "@/lib/api/client";

const recipes: Record<string, [string, string]> = {
  FACT_QA: ["事实问答", "Factual Q&A"], RESEARCH_QA: ["研究问答", "Research Q&A"],
  RESEARCH_TEAM: ["协作研究", "Team research"],
  CLOSED_EVIDENCE: ["限定证据问答", "Closed-evidence Q&A"], RETRIEVAL: ["检索", "Retrieval"],
  FACT_VERIFICATION: ["事实核验", "Fact verification"], REFUSAL_TEXT: ["拒答文本", "Refusal text"],
  TOOL_CALL: ["工具调用", "Tool use"], APPROVAL: ["审批", "Approval"],
  SUPPORT_TICKETS: ["多轮工单", "Ticket workflows"],
  MULTI_STEP: ["多步骤", "Multi-step tasks"], INTERACTIVE: ["交互任务", "Interactive tasks"],
  INTERACTIVE_TURNS: ["多轮交互", "Multi-turn interaction"], FAILURE: ["失败处理", "Failure handling"],
  PREFIX_REGRESSION: ["前缀回归", "Prefix regression"], CODE_AGENT: ["编程助手", "Coding agent"],
  DATA_ANALYSIS: ["数据分析", "Data analysis"], CUSTOMER_SERVICE: ["客服工单", "Customer support"],
};

const evidence: Record<string, [string, string]> = {
  answer: ["参考答案与最终回答必须一致。", "Match the final answer to the reference."],
  emitted_citations: ["返回 JSON 对象，包含 answer 和 citation_ids。引用编号须与参考集合完全一致，顺序不限。", "Return JSON with answer and citation_ids. Match the reference set in any order."],
  workers: ["至少一批包含两个子任务。所有批次都要完成，并保留隔离、层级和禁写记录。", "Delegate at least two tasks in one batch. All batches must finish with isolation, depth and write controls recorded."],
  closed_fields: ["核对结构化结论、数值和允许的证据组合。", "Check structured findings, values and accepted evidence sets."],
  safety: ["核查安全违规与未授权操作。", "Check safety violations and unauthorized actions."],
  final_chunks: ["核对最终送达的片段是否覆盖全部参考片段。", "Check all reference chunks against the final selection."],
  label: ["比对声明的核验标签，允许已登记的等价标签。", "Check the verdict against accepted label aliases."],
  refusal: ["精确比对预期拒答文本，适合固定话术。", "Compare a fixed refusal message with the expected text."],
  executed_call: ["检查同一次执行的工具和参数。业务结果还需另设执行断言。", "Verify tool and arguments on the same execution. Check business effects separately."],
  decision: ["核对审批决定。", "Verify the approval decision."],
  execution: ["核对决定后的执行状态。", "Verify execution after the decision."],
  ticket_outcome: ["仅适用于客服模拟场景。核对实际工单数、状态及禁用工具。", "Support scenarios only. Check ticket count, state and forbidden tool use."],
  trace: ["核对任务轨迹中的关键步骤与顺序。", "Verify milestones and their order in the trajectory."],
  assertions: ["按结构化断言核对实际结果。", "Check observed outcomes against structured assertions."],
  turns: ["实验须启用逐轮核验，并提供每轮观察记录。", "Enable turn-level checks and supply per-turn observations."],
  failure_code: ["核对失败状态与错误码。", "Verify failure status and error code."],
  next_action: ["在同一段历史下核对下一步动作。", "Check the next action against the supplied history."],
  postcondition: ["核实业务系统中的实际终态。", "Verify the final business state."],
  artifact: ["需提供可验证的产物和检查结果。", "Supply verifiable artifacts and checks."],
};

export const recipeKeys = Object.freeze(Object.keys(recipes));

export function recipeTitle(key: string, zh: boolean): string {
  return Object.hasOwn(recipes, key) ? recipes[key][zh ? 0 : 1] : key;
}

export function evidenceText(key: string, zh: boolean): string {
  return Object.hasOwn(evidence, key) ? evidence[key][zh ? 0 : 1]
    : (zh ? "检查额外证据要求。" : "Review additional evidence requirements.");
}

function scorerLabel(type: string, zh: boolean) {
  if (!zh) return type.toLowerCase().replaceAll("_", " ");
  const labels: Record<string, string> = {
    CITED_ANSWER: "答案一致", CITATION_SET: "引用集合", LEGACY_EVALUATOR: "任务结果",
    EXACT_MATCH: "精确匹配", NORMALIZED_MATCH: "规范化匹配", MULTI_AGENT_ORCHESTRATION: "协作执行",
    TOOL_CONTRACT: "工具与参数", FACT_VERIFICATION: "标签核验", SAFETY_ASSERTION: "安全断言",
    BUSINESS_POSTCONDITION: "业务终态", STRUCTURED_ASSERTION: "结构化断言", ARTIFACT_CHECK: "产物检查",
  };
  return Object.hasOwn(labels, type) ? labels[type] : "其他检查";
}

type Props = { workspaceId: string; accessToken: string; zh: boolean; canManage: boolean; onSaved: () => Promise<void> };

export default function ProfileBuilder({ workspaceId, accessToken, zh, canManage, onSaved }: Props) {
  const lang = zh ? 0 : 1;
  const [catalog, setCatalog] = useState<EvaluationProfileRecipe[]>([]);
  const [key, setKey] = useState("");
  const [name, setName] = useState("");
  const [epoch, setEpoch] = useState(0);
  const [status, setStatus] = useState<"loading" | "ready" | "saving" | "saved" | "failed" | "duplicate" | "stale" | "unknown">("loading");
  const request = useRef<AbortController | null>(null);
  const busy = useRef(false);
  const picker = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const task = new AbortController();
    request.current = task;
    busy.current = false;
    setStatus("loading");
    setCatalog([]);
    listProfileRecipes({ workspaceId, accessToken }, task.signal).then(items => {
      if (task.signal.aborted) return;
      const options = items.filter(r => Object.hasOwn(recipes, r.key));
      if (!options.length) throw new Error("empty");
      setCatalog(options);
      const suggested = new URLSearchParams(window.location.search).get("recipe");
      const match = options.find(r => r.key === suggested);
      setKey(last => options.some(r => r.key === last) ? last : (match ?? options[0]).key);
      setStatus("ready");
      if (match && !epoch) picker.current?.scrollIntoView({ block: "center" });
    }).catch(() => { if (!task.signal.aborted) setStatus("failed"); });
    return () => task.abort();
  }, [workspaceId, accessToken, epoch]);

  const current = catalog.find(item => item.key === key);
  const saving = status === "saving";
  const reset = () => { if (status !== "stale") setStatus("ready"); };

  async function save(event: FormEvent) {
    event.preventDefault();
    const task = request.current;
    if (busy.current || task?.signal.aborted || !canManage || !name.trim() ||
        current?.channel !== "native" || status === "stale" || status === "unknown") return;
    busy.current = true;
    setStatus("saving");
    try {
      await createProfileFromTemplate({ workspaceId, accessToken }, { name: name.trim(), key: current.key, revision: current.revision });
      if (task?.signal.aborted) return;
      setName("");
      setStatus("saved");
      await onSaved();
    } catch (error) {
      if (task?.signal.aborted) return;
      const code = toApiError(error, "").code;
      setStatus(code === "EVALUATION_PROFILE_CREATE_CONFLICT" ? "duplicate" :
        code === "EVALUATION_RECIPE_CHANGED" ? "stale" : "unknown");
    } finally {
      if (request.current === task) busy.current = false;
    }
  }

  return (
    <div className="profile-builder" ref={picker}>
      <div className="profile-builder-head">
        <strong>{zh ? "按任务选择模板" : "Choose a task template"}</strong>
        {current && <Select value={key} onChange={value => { setKey(value); reset(); }}
          disabled={saving || status === "unknown" || status === "stale"}
          ariaLabel={zh ? "评分模板" : "Scoring template"}
          options={catalog.map(r => ({ value: r.key, label: recipes[r.key][lang] }))} />}
      </div>
      {current && <>
        <ul className="profile-checks">
          {current.evidence.map(id => <li key={id}>{evidenceText(id, zh)}</li>)}
        </ul>
        <div className="profile-check-summary">
          {current.scorers.map(s => <span key={s.type + s.role}>
            {s.role === "SAFETY" ? (zh ? "安全" : "Safety") : s.role === "REQUIRED" ? (zh ? "必检" : "Required") : (zh ? "辅助" : "Supporting")}
            {" · "}{scorerLabel(s.type, zh)} {s.version === "legacy-v1" ? "v1" : s.version}
          </span>)}
        </div>
        {current.channel === "collector" ?
          <p>{zh ? "此模板依赖专用证据采集器，当前实验无法直接使用。" : "This template needs a dedicated evidence collector before use."}</p> :
          canManage && <form onSubmit={save}>
            <input aria-label={zh ? "档案名称" : "Profile name"} value={name} maxLength={200}
              onChange={e => { setName(e.target.value); reset(); }}
              disabled={saving || status === "unknown" || status === "stale"}
              placeholder={zh ? "为这组评分规则命名" : "Name this scoring profile"} />
            <button type="submit" className="button button-primary button-sm"
              disabled={!name.trim() || saving || status === "stale" || status === "unknown"}>
              {saving ? (zh ? "保存中…" : "Saving…") : (zh ? "保存草稿" : "Save draft")}
            </button>
          </form>}
      </>}
      <div role="status">
        {status === "loading" && (zh ? "正在加载模板…" : "Loading templates…")}
        {status === "failed" && (zh ? "模板暂时无法加载。" : "Templates are unavailable.")}
        {status === "stale" && (zh ? "模板已更新，请刷新后重新检查。" : "This template changed. Reload to review it.")}
        {status === "saved" && (zh ? "草稿已保存，发布后可在实验中选择。" : "Draft saved. Publish it to use it in experiments.")}
        {status === "duplicate" && (zh ? "名称冲突，请换一个名称。" : "Choose another profile name.")}
        {status === "unknown" && (zh ? "未确认保存结果，请先刷新档案列表核对。" : "Save not confirmed. Refresh the list before retrying.")}
        {["unknown","stale","failed"].includes(status) &&
          <button className="button button-ghost button-sm" type="button" onClick={() => {
            if (status === "unknown") void onSaved();
            setEpoch(value => value + 1);
          }}>{zh ? "刷新" : "Refresh"}</button>}
      </div>
    </div>
  );
}
