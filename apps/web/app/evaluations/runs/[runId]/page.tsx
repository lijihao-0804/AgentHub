import RunDetailClient from "@/app/evaluations/runs/[runId]/run-detail-client";

export default async function EvaluationRunPage({
  params,
  searchParams,
}: {
  params: Promise<{ runId: string }>;
  searchParams: Promise<{ review?: string | string[] }>;
}) {
  const { runId } = await params;
  const { review } = await searchParams;
  const blindOnly = Array.isArray(review) ? review.includes("blind") : review === "blind";
  return <RunDetailClient runId={runId} blindOnly={blindOnly} />;
}
