"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { Panel } from "@/components/ui/states";
import type { MessageKey } from "@/i18n/messages";
import { useI18n } from "@/i18n/provider";
import { toApiError } from "@/lib/api/client";
import {
  acceptInvitation, addWorkspaceMember, listInvitations, organizationRoles,
  requestInvitation, validMemberId, workspaceRoles, type Invitation, type Member,
} from "@/lib/api/tenancy";

// Each controller belongs to a keyed account or grant form. A late response
// must never update the next account or reload its tenancy directory.
function useOperation() {
  const active = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => () => { active.current?.abort(); }, []);
  const run = useCallback(async (task: (signal: AbortSignal) => Promise<void>) => {
    if (active.current && !active.current.signal.aborted) return;
    const request = new AbortController();
    active.current = request;
    setBusy(true);
    setFailed(false);
    try {
      await task(request.signal);
    } catch {
      if (!request.signal.aborted) setFailed(true);
    } finally {
      if (active.current === request && !request.signal.aborted) {
        active.current = null;
        setBusy(false);
      }
    }
  }, []);
  return { busy, failed, run };
}

type Roles = Record<string, MessageKey>;

export function InvitationInbox({ roles }: { roles: Roles }) {
  const { t, formatDateTime } = useI18n();
  const { accessToken, userId, reloadTenancy } = useFrontendSession();
  const [rows, setRows] = useState<Invitation[]>([]);
  const [notice, setNotice] = useState<MessageKey | null>(null);
  const { busy, failed, run } = useOperation();
  const [revision, setRevision] = useState(0);
  const token = useRef(accessToken);
  useEffect(() => { token.current = accessToken; }, [accessToken]);
  useEffect(() => {
    setRows([]);
    setNotice(null);
    void run(async signal => {
      const inbox = await listInvitations(token.current, signal);
      if (!signal.aborted) setRows(inbox.filter(item => Date.parse(item.expires_at) > Date.now()));
    });
  }, [revision, run]);

  function accept(item: Invitation) {
    void run(async signal => {
      setNotice(null);
      try {
        if (Date.parse(item.expires_at) <= Date.now()) {
          setNotice("settings.members.expired");
          return;
        }
        await acceptInvitation(accessToken, userId, item, signal);
        if (signal.aborted) return;
        setNotice(item.role === "MEMBER" ? "settings.members.joinedMember" : "settings.members.joined");
        await reloadTenancy();
      } catch (error) {
        if (signal.aborted) return;
        if (toApiError(error, "").status !== 404) throw error;
        setNotice("settings.members.expired");
      } finally {
        // A missing receipt may still mean the request committed. Re-read
        // the inbox before offering another attempt.
        if (!signal.aborted) setRows(current => current.filter(row => row.id !== item.id));
      }
    });
  }

  return (
    <Panel title={t("settings.members.invitations")} actions={
      <button className="button button-ghost" type="button" disabled={busy}
        onClick={() => {
          setRevision(value => value + 1);
          // A previously accepted member may now have a workspace grant.
          void reloadTenancy();
        }}>{t("common.refresh")}</button>
    }>
      <p className="state-hint">{t("settings.members.yourId")} <code className="member-email">{userId}</code></p>
      {failed && <p role="alert">{t("settings.members.inboxFailed")}</p>}
      {notice && <p className="inline-notice" role="status">{t(notice)}</p>}
      {busy && <p role="status">{t("common.loading")}</p>}
      {!busy && !notice && !failed && !rows.length && <p className="state-hint">{t("settings.members.noInvitations")}</p>}
      {rows.map(item => (
        <div className="eval-form" key={item.id}>
          <strong className="member-email">{item.organization_name}</strong>
          <span>{t(roles[item.role])} · {t("settings.members.expires", { time: formatDateTime(item.expires_at) })}</span>
          <p className="state-hint">{t(item.role === "MEMBER" ? "settings.members.separate" : "settings.members.inherits")}</p>
          <div className="form-actions">
            <button type="button" className="button button-primary" disabled={busy}
              onClick={() => accept(item)}>{t("settings.members.accept", { name: item.organization_name })}</button>
          </div>
        </div>
      ))}
    </Panel>
  );
}

export function InviteForm({ roles }: { roles: Roles }) {
  const { t } = useI18n();
  const { organizations, organizationId, permissions, accessToken, connected } = useFrontendSession();
  const managed = organizations.filter(org =>
    (org.org_role === "OWNER" || org.org_role === "ADMIN") &&
    (!connected || (org.id === organizationId && permissions?.includes("organization_management"))));
  const [selected, setSelected] = useState("");
  const org = managed.find(item => item.id === selected) ?? managed[0];
  if (!org) return null;
  return (
    <Panel title={t("settings.members.invite")}>
      {managed.length > 1 && <Select value={org.id} onChange={setSelected} ariaLabel={t("settings.organization")}
        options={managed.map(item => ({ value: item.id, label: item.name }))} />}
      <GrantForm key={org.id + org.org_role} roles={roles} title={org.name}
        choices={organizationRoles.filter(role => role !== "OWNER" || org.org_role === "OWNER")}
        submit={(id, role, signal) => requestInvitation(accessToken, org.id, id, role, signal)} />
    </Panel>
  );
}

export function WorkspaceGrant({ roles, candidates, refresh }: {
  roles: Roles; candidates: Member[]; refresh: () => Promise<void>;
}) {
  const { t } = useI18n();
  const { workspaceId, accessToken, workspaces, permissions } = useFrontendSession();
  if (!permissions?.includes("workspace_administration") || !permissions.includes("organization_management")) return null;
  return (
    <Panel title={t("settings.members.grant")} actions={
      <button type="button" className="button button-ghost" onClick={() => void refresh()}>{t("common.refresh")}</button>
    }>
      <p className="state-hint">{t("settings.members.grantHint")}</p>
      <GrantForm roles={roles} choices={workspaceRoles} candidates={candidates}
        title={workspaces.find(item => item.id === workspaceId)?.name ?? ""}
        submit={async (id, role, signal) => {
          await addWorkspaceMember(accessToken, workspaceId, id, role, signal);
          if (!signal.aborted) await refresh();
        }} />
    </Panel>
  );
}

function GrantForm<R extends string>({ title, roles, choices, candidates, submit }: {
  title: string; roles: Roles; choices: readonly R[]; candidates?: Member[];
  submit: (id: string, role: R, signal: AbortSignal) => Promise<void>;
}) {
  const { t } = useI18n();
  const { userId } = useFrontendSession();
  const [target, setTarget] = useState("");
  const [role, setRole] = useState<R>(choices[0]);
  const [confirmed, setConfirmed] = useState(false);
  const { busy, failed, run } = useOperation();
  const id = target.trim();
  const valid = choices.includes(role) && validMemberId(id) && id.toLowerCase() !== userId.toLowerCase() &&
    (!candidates || candidates.some(member => member.user_id === id));
  const label = t(candidates ? "settings.members.grant" : "settings.members.invite");
  function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !valid) return;
    void run(async signal => {
      setConfirmed(false);
      await submit(id, role, signal);
      if (signal.aborted) return;
      setTarget("");
      setRole(choices[0]);
      setConfirmed(true);
    });
  }
  return (
    <form className="eval-form" aria-label={label} aria-busy={busy} onSubmit={send}>
      <strong className="member-email">{title}</strong>
      {candidates ? <Select value={target} disabled={busy || !candidates.length} ariaLabel={t("settings.members.orgTitle")}
        placeholder={t("settings.members.chooseMember")}
        options={candidates.map(member => ({ value: member.user_id, label: member.email || member.user_id }))}
        onChange={value => { setTarget(value); setConfirmed(false); }} />
        : <label>{t("settings.members.targetId")}
          <input value={target} autoComplete="off" spellCheck={false} disabled={busy}
            onChange={event => { setTarget(event.target.value); setConfirmed(false); }} />
          <span className="state-hint">{t("settings.members.targetHint")}</span>
        </label>}
      <Select value={role} ariaLabel={t("settings.members.role")} disabled={busy}
        onChange={value => { setRole(choices.find(item => item === value) ?? choices[0]); setConfirmed(false); }}
        options={choices.map(value => ({ value, label: t(roles[value]) }))} />
      {!candidates && role !== "MEMBER" && <p className="state-hint">{t("settings.members.inherits")}</p>}
      {failed && <p role="alert">{t("settings.members.unconfirmed")}</p>}
      {confirmed && <p className="inline-notice" role="status">{t(candidates ? "settings.members.granted" : "settings.members.received")}</p>}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={busy || !valid}>{busy ? t("common.loading") : label}</button>
      </div>
    </form>
  );
}
