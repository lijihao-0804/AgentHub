import { apiRequest, isRecord } from "@/lib/api/client";

/**
 * Organization / workspace listing for the control plane shell.
 *
 * Organization invitations and explicit workspace grants are separate actions.
 */

export type Organization = {
  id: string;
  name: string;
  org_role: string;
};

export function canCreateWorkspaceIn(organization: Organization | undefined): boolean {
  return organization?.org_role === "OWNER" || organization?.org_role === "ADMIN";
}

export type Workspace = {
  id: string;
  organization_id: string;
  name: string;
  // Caller-relative access, present on the single-workspace read (absent on
  // list responses).
  org_role?: string | null;
  workspace_role?: string | null;
  permissions?: string[];
};

/**
 * Accepts both a bare array and the `{ items: [...] }` envelope so the
 * client stays correct whichever list shape the endpoint returns.
 */
export function listItems<T>(payload: unknown): T[] {
  if (Array.isArray(payload)) return payload as T[];
  if (isRecord(payload) && Array.isArray(payload.items)) return payload.items as T[];
  return [];
}

/**
 * Same envelope tolerance as ``listItems`` but honest about protocol drift:
 * an unrecognized shape is ``null`` ("failed to parse"), not ``[]`` ("genuinely
 * empty"). The shell must be able to tell those apart -- treating a failed
 * tenancy read as "no workspaces" would wipe the remembered selection.
 */
export function listEnvelope<T>(payload: unknown): T[] | null {
  if (Array.isArray(payload)) return payload as T[];
  if (isRecord(payload) && Array.isArray(payload.items)) return payload.items as T[];
  return null;
}

export async function listOrganizations(accessToken: string): Promise<Organization[] | null> {
  const payload = await apiRequest<unknown>("/api/v1/organizations", accessToken);
  return listEnvelope<Organization>(payload);
}

export async function listWorkspaces(accessToken: string): Promise<Workspace[] | null> {
  const payload = await apiRequest<unknown>("/api/v1/workspaces", accessToken);
  return listEnvelope<Workspace>(payload);
}

/**
 * Reads one workspace with the caller's own role and permissions: the shell
 * uses it for the active workspace, so the UI can present a role-appropriate
 * surface instead of letting users discover 403s by submit.
 */
export function getWorkspace(workspaceId: string, accessToken: string, signal?: AbortSignal): Promise<Workspace> {
  return apiRequest<Workspace>(`/api/v1/workspaces/${encodeURIComponent(workspaceId)}`, accessToken, { signal });
}

export function createOrganization(accessToken: string, body: { name: string }): Promise<Organization> {
  return apiRequest<Organization>("/api/v1/organizations", accessToken, {
    method: "POST",
    body: { name: body.name },
  });
}

export function createWorkspace(
  accessToken: string,
  body: { organization_id: string; name: string },
): Promise<Workspace> {
  return apiRequest<Workspace>("/api/v1/workspaces", accessToken, {
    method: "POST",
    body: { organization_id: body.organization_id, name: body.name },
  });
}

// ---------- Members ----------

export type Member = { user_id: string; email: string; role: string };

export const organizationRoles = ["MEMBER", "ADMIN", "OWNER"] as const;
export const workspaceRoles = ["VIEWER", "DEVELOPER", "APPROVER", "RECONCILER", "RELEASE_MANAGER"] as const;
export type Invitation = {
  id: string;
  organization_id: string;
  organization_name: string;
  role: typeof organizationRoles[number];
  expires_at: string;
};

const inbox = "/api/v1/organization-invitations";
export const validMemberId = (value: string) =>
  /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(value);

export async function listInvitations(token: string, signal: AbortSignal): Promise<Invitation[]> {
  const rows = await apiRequest<Invitation[]>(inbox, token, { signal });
  if (!Array.isArray(rows) || !rows.every(row => row && validMemberId(row.id) &&
    validMemberId(row.organization_id) && typeof row.organization_name === "string" &&
    organizationRoles.includes(row.role) && typeof row.expires_at === "string" &&
    Number.isFinite(Date.parse(row.expires_at))) || new Set(rows.map(row => row.id)).size !== rows.length) {
    throw new Error("Invalid invitation list");
  }
  return rows;
}

export async function requestInvitation(
  token: string, organizationId: string, userId: string, role: Invitation["role"], signal: AbortSignal,
): Promise<void> {
  const receipt = await apiRequest<unknown>(
    `/api/v1/organizations/${encodeURIComponent(organizationId)}/members`, token,
    { method: "POST", body: { user_id: userId, role }, signal },
  );
  // Never render a legacy member response or infer that the recipient exists.
  if (!isRecord(receipt) || receipt.status !== "received" || Object.keys(receipt).length !== 1) {
    throw new Error("Invalid invitation receipt");
  }
}

export async function acceptInvitation(
  token: string, userId: string, invitation: Invitation, signal: AbortSignal,
): Promise<void> {
  const member = await apiRequest<Member>(`${inbox}/${encodeURIComponent(invitation.id)}/accept`, token,
    { method: "POST", signal });
  if (member?.user_id !== userId || member.role !== invitation.role) throw new Error("Unconfirmed invitation");
}

export async function addWorkspaceMember(
  token: string, workspaceId: string, userId: string, role: typeof workspaceRoles[number], signal: AbortSignal,
): Promise<void> {
  const member = await apiRequest<Member>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/members`, token,
    { method: "POST", body: { user_id: userId, role }, signal },
  );
  if (member?.user_id !== userId || member.role !== role) throw new Error("Unconfirmed workspace grant");
}

export function listOrganizationMembers(
  organizationId: string,
  accessToken: string,
): Promise<Member[]> {
  return apiRequest<Member[]>(
    `/api/v1/organizations/${encodeURIComponent(organizationId)}/members`,
    accessToken,
  );
}

export async function removeOrganizationMember(
  organizationId: string,
  userId: string,
  accessToken: string,
): Promise<void> {
  await apiRequest<unknown>(
    `/api/v1/organizations/${encodeURIComponent(organizationId)}/members/${encodeURIComponent(userId)}`,
    accessToken,
    { method: "DELETE" },
  );
}

export function listWorkspaceMembers(
  workspaceId: string,
  accessToken: string,
): Promise<Member[]> {
  return apiRequest<Member[]>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/members`,
    accessToken,
  );
}

export async function removeWorkspaceMember(
  workspaceId: string,
  userId: string,
  accessToken: string,
): Promise<void> {
  await apiRequest<unknown>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(userId)}`,
    accessToken,
    { method: "DELETE" },
  );
}
