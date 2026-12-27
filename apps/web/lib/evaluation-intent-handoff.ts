"use client";

export type EvaluationHandoff = {
  recipe: string;
  datasetId: string;
  versionId: string;
  profileVersionId: string;
  name: string;
  checkTurns: boolean;
};

type Scope = { workspaceId: string; userId: string; sessionId: string };
const lifetimeMs = 60_000;

// One slot in this document's JS realm. Never populate it during server rendering.
let pending: { scope: Scope; value: EvaluationHandoff; expires: number; timer: number } | undefined;

function discard() {
  if (!pending) return;
  window.clearTimeout(pending.timer);
  window.removeEventListener("pagehide", discard);
  pending = undefined;
}

export function rememberEvaluationHandoff(scope: Scope, value: EvaluationHandoff): void {
  if (typeof window === "undefined") return;
  discard();
  const { workspaceId, userId, sessionId } = scope;
  const { recipe, datasetId, versionId, profileVersionId, name, checkTurns } = value;
  if (![workspaceId, userId, sessionId].every(id => typeof id === "string" && id.trim()) ||
      ![recipe, datasetId, versionId, profileVersionId, name].every(field => typeof field === "string") ||
      typeof checkTurns !== "boolean") return;

  pending = {
    scope: { workspaceId, userId, sessionId },
    value: { recipe, datasetId, versionId, profileVersionId, name, checkTurns },
    expires: Date.now() + lifetimeMs,
    timer: window.setTimeout(discard, lifetimeMs),
  };
  window.addEventListener("pagehide", discard);
}

/** Only a matching identity may wait for an in-flight permission check. */
export function takeEvaluationHandoff(scope: Scope, awaitingPermissions = false): EvaluationHandoff | undefined {
  const draft = pending;
  if (!draft) return;
  const matches = Date.now() < draft.expires && draft.scope.workspaceId === scope.workspaceId &&
    draft.scope.userId === scope.userId && draft.scope.sessionId === scope.sessionId;
  if (matches && awaitingPermissions) return;
  discard();
  return matches ? draft.value : undefined;
}
