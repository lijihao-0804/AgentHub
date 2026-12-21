import RunDetailClient from "@/app/evaluations/runs/[runId]/run-detail-client";

export default async function EvaluationRunPage({
  params,
  searchParams,
}: {
  params: Promise<{ runId: string }>;
  searchParams: Promise<{ review?: string | string[] }>;
}) {
  const { runId } = await params;
  return <RunDetailClient runId={runId} blindOnly={(await searchParams).review === "blind"} />;
}
