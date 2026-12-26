import Link from "next/link";
import { Fragment } from "react";

import type { EvaluationProfilePreview } from "@/lib/api/evaluation";

const reasons = {
  INCOMPATIBLE_SCORER: [
    "评分器与任务类型不匹配，请更换评分配置。",
    "A scorer does not match the tasks. Choose another scoring profile.",
  ],
  NO_TASK_CRITERION: [
    "缺少判定任务是否完成的标准，请选择包含任务判定条件的配置。",
    "Choose a profile that defines how to judge task completion.",
  ],
  CLOSED_EVIDENCE_REQUIRED: [
    "这些任务要求依据限定证据评分，请选择支持该方式的配置。",
    "These tasks require a profile that scores against a closed set of evidence.",
  ],
  INTERACTIVE_VERSION_MISMATCH: [
    "请将交互任务评分版本调至与评分配置一致。",
    "Match the interactive task evaluator version to the selected profile.",
  ],
  MISSING_REFERENCE: [
    "任务缺少评分所需的参考答案，请更换数据集版本或评分配置。",
    "Reference answers are missing. Choose another dataset version or scoring profile.",
  ],
  UNSUPPORTED_CATEGORY: [
    "当前评分方式不支持部分任务类型，请更换评分方式或数据集版本。",
    "Some task types are unsupported. Choose different scoring or another dataset version.",
  ],
} as const;

const tasks = {
  RETRIEVAL: ["检索", "Retrieval"],
  KNOWLEDGE_QA: ["知识问答", "Knowledge Q&A"],
  TOOL: ["工具调用", "Tool use"],
  NO_ANSWER: ["无答案", "Unanswerable questions"],
  FACT_VERIFICATION: ["事实核验", "Fact verification"],
  APPROVAL: ["审批", "Approval"],
  MULTI_STEP: ["多步骤", "Multi-step tasks"],
  FAILURE: ["失败处理", "Failure handling"],
  INTERACTIVE: ["交互任务", "Interactive tasks"],
  PREFIX_REGRESSION: ["前缀回归", "Prefix regression"],
} as const;

const templates = {
  FACT_QA: ["事实问答", "Factual Q&A"],
  RESEARCH_QA: ["研究问答", "Research Q&A"],
  RESEARCH_TEAM: ["协作研究", "Team research"],
  CLOSED_EVIDENCE: ["限定证据问答", "Closed-evidence Q&A"],
  RETRIEVAL: tasks.RETRIEVAL,
  FACT_VERIFICATION: tasks.FACT_VERIFICATION,
  REFUSAL_TEXT: ["拒答文本", "Refusal text"],
  TOOL_CALL: tasks.TOOL,
  APPROVAL: tasks.APPROVAL,
  MULTI_STEP: tasks.MULTI_STEP,
  SUPPORT_TICKETS: ["多轮工单", "Ticket workflows"],
  INTERACTIVE: tasks.INTERACTIVE,
  INTERACTIVE_TURNS: ["多轮交互", "Multi-turn interaction"],
  FAILURE: tasks.FAILURE,
  PREFIX_REGRESSION: tasks.PREFIX_REGRESSION,
} as const;

type Labels = Record<string, readonly [string, string]>;

export default function ProfilePreflight({ preview, failed, onRetry, split, zh }: {
  preview?: EvaluationProfilePreview;
  failed: boolean;
  onRetry: () => void;
  split: string;
  zh: boolean;
}) {
  const label = (labels: Labels, id: string, fallback: string) =>
    Object.hasOwn(labels, id) ? labels[id][zh ? 0 : 1] : fallback;
  const dev = split === "DEV" && preview?.split === "DEV";
  const categories = dev ? [...new Set(preview.categories.map(
    id => label(tasks, id, zh ? "其他任务" : "Other tasks"),
  ))].join(zh ? "、" : ", ") : "";
  // Only documented native recipe keys may become URLs. Never forward opaque server text.
  const recommended = dev ? [...new Set(preview.recommended)].filter(
    (key): key is keyof typeof templates => Object.hasOwn(templates, key),
  ) : [];
  const generic = zh ? "请更换评分配置或数据集版本。" : "Choose a different scoring profile or dataset version.";
  const messages = preview && !preview.compatible
    ? new Set(preview.reasons.length ? preview.reasons.map(id => label(reasons, id, generic)) : [generic])
    : null;

  return (
    <div aria-live="polite" aria-atomic="true">
      {failed ? (
        <div className="inline-error">
          {zh ? "评分预检失败，请重试后再创建实验。" : "Scoring check failed. Retry before creating the experiment."}
          <button className="button button-ghost button-sm" type="button" onClick={onRetry}>
            {zh ? "重新预检" : "Retry check"}
          </button>
        </div>
      ) : !preview ? (
        <p className="state-hint">{zh ? "正在检查评分方式与任务是否匹配…" : "Checking scoring compatibility…"}</p>
      ) : (
        <>
          <p className={preview.compatible ? "state-title" : "inline-error"}>
            {preview.compatible
              ? (zh ? "评分方式与任务匹配" : "Scoring matches the tasks")
              : (zh ? "评分方式与任务不匹配" : "Scoring does not match the tasks")}
          </p>
          {messages && [...messages].map(message => <p className="state-hint" key={message}>{message}</p>)}
          {categories && <p className="state-hint">{zh ? "开发集任务包括" : "Development tasks include "}{categories}{zh ? "。" : "."}</p>}
          {dev && preview.recommended.length > 0 && (
            <p className="state-hint">
              {recommended.length > 0 ? (
                <>
                  {zh ? "推荐模板有" : "Suggested templates include "}
                  {recommended.map((key, index) => (
                    <Fragment key={key}>
                      {index > 0 && (zh ? "、" : ", ")}
                      <Link href={`/evaluations/platform?recipe=${encodeURIComponent(key)}`}>
                        {templates[key][zh ? 0 : 1]}
                      </Link>
                    </Fragment>
                  ))}
                  {zh ? "。" : "."}
                </>
              ) : <Link href="/evaluations/platform">{zh ? "查看评分档案" : "View scoring profiles"}</Link>}
            </p>
          )}
        </>
      )}
      <p className="state-hint">{zh
        ? "预检只检查静态任务适配，不消耗留出集额度，也不代表裁判已校准。"
        : "This static check uses no holdout exposure and does not verify judge calibration."}</p>
    </div>
  );
}
