"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";

import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import TechnicalDetails from "@/components/ui/technical-details";
import StatusBadge from "@/components/ui/status-badge";
import type { StatusTone } from "@/components/ui/badge-tones";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { errorHintKey, type AuthInput } from "@/lib/api/client";
import {
  BOOLEAN_CAPABILITIES,
  buildModelCapabilities,
  createModelProfile,
  createProviderCredential,
  listModelProfiles,
  listProviderCredentials,
  patchModelProfile,
  patchProviderCredential,
  rotateProviderCredentialSecret,
  testModelProfile,
  type BooleanCapability,
  type ModelProfile,
  type ModelProfileTestResult,
  type ProviderCredential,
} from "@/lib/api/models";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import SettingsLayout from "@/app/settings/settings-layout";
import type { MessageKey } from "@/i18n/messages";

/**
 * Backend defaults for a new profile; semantics stay server-owned.
 * Capabilities start off false — a capability is something the operator
 * declares, never something the UI infers from provider or model name.
 */
const DEFAULT_PROFILE_FORM = {
  provider_credential_id: "",
  model: "",
  temperature: "0",
  max_tokens: "2048",
  timeout_seconds: "60",
  fallback_profile_id: "",
  tool_calling: false,
  streaming: false,
  structured_output: false,
  vision: false,
  max_context_tokens: "",
};

const DEFAULT_CREDENTIAL_FORM = { provider: "", name: "", secret: "", base_url: "" };

/**
 * The providers the backend accepts. This is a closed set server-side —
 * anything else is rejected with INVALID_PROVIDER (422) — so the field is
 * a select, not free text.
 *
 * `defaultBaseUrl` is the endpoint prefilled on selection. An empty
 * string means the provider has no canonical endpoint and the operator
 * must supply one (`openai-compatible`), or that the SDK default is
 * correct and the field may stay empty.
 */
const PROVIDER_OPTIONS: Array<{ value: string; labelKey: MessageKey; defaultBaseUrl: string }> = [
  { value: "openai", labelKey: "settings.models.providerOpenai", defaultBaseUrl: "https://api.openai.com/v1" },
  { value: "deepseek", labelKey: "settings.models.providerDeepseek", defaultBaseUrl: "https://api.deepseek.com/v1" },
  { value: "openai-compatible", labelKey: "settings.models.providerCompatible", defaultBaseUrl: "" },
];

const PROVIDER_DEFAULT_BASE_URLS = PROVIDER_OPTIONS.map((option) => option.defaultBaseUrl).filter(
  (url) => url !== "",
);

/**
 * Selecting a provider fills in its endpoint, but never discards an
 * endpoint the operator typed: the previous value is only replaced when
 * it is empty or is another provider's prefilled default.
 */
function nextBaseUrl(currentBaseUrl: string, provider: string): string {
  const trimmed = currentBaseUrl.trim();
  const replaceable = trimmed === "" || PROVIDER_DEFAULT_BASE_URLS.includes(trimmed);
  if (!replaceable) return currentBaseUrl;
  return PROVIDER_OPTIONS.find((option) => option.value === provider)?.defaultBaseUrl ?? "";
}

const TEST_STATUS_LABEL: Record<ModelProfileTestResult["status"], MessageKey> = {
  healthy: "settings.models.healthy",
  degraded: "settings.models.degraded",
  unavailable: "settings.models.unavailable",
};

const TEST_STATUS_TONE: Record<ModelProfileTestResult["status"], StatusTone> = {
  healthy: "success",
  degraded: "warning",
  unavailable: "danger",
};

const CAPABILITY_LABEL: Record<BooleanCapability, MessageKey> = {
  tool_calling: "settings.models.toolCalling",
  streaming: "settings.models.streaming",
  structured_output: "settings.models.structuredOutput",
  vision: "settings.models.vision",
};

function numberValue(value: number | string): number {
  return typeof value === "number" ? value : Number(value);
}

/** Blank is valid (the key is omitted); anything else must be a positive integer. */
function validMaxContextTokens(value: string): boolean {
  const trimmed = value.trim();
  if (trimmed === "") return true;
  const parsed = Number(trimmed);
  return Number.isInteger(parsed) && parsed > 0;
}

export default function ModelSettingsPage() {
  const { t, formatDateTime, locale } = useI18n();
  const { connected, sessionId, workspaceId, permissions } = useFrontendSession();
  const manageCredentials = permissions?.includes("workspace_administration") === true;
  const manageProfiles = permissions?.includes("agent_edit") === true;

  const listFormat = new Intl.ListFormat(locale, { style: "long", type: "conjunction" });
  function missingFieldsHint(fields: string[]): string | null {
    if (fields.length === 0) return null;
    return t("settings.models.missingFields", { fields: listFormat.format(fields) });
  }

  const loadCredentials = useCallback((auth: AuthInput) => listProviderCredentials(auth), []);
  const loadProfiles = useCallback((auth: AuthInput) => listModelProfiles(auth), []);

  const credentials = useWorkspaceData<ProviderCredential[]>(loadCredentials, `credentials:${workspaceId}`);
  const profiles = useWorkspaceData<ModelProfile[]>(loadProfiles, `profiles:${workspaceId}`);

  const credentialMutation = useWorkspaceMutation(`credentials:${workspaceId}`);
  const profileMutation = useWorkspaceMutation(`profiles:${workspaceId}`);
  const testMutation = useWorkspaceMutation(`model-profile-test:${workspaceId}`);

  const [credentialForm, setCredentialForm] = useState(DEFAULT_CREDENTIAL_FORM);
  const [showCredentialForm, setShowCredentialForm] = useState(false);
  const [editingCredentialId, setEditingCredentialId] = useState<string | null>(null);
  const [editCredentialForm, setEditCredentialForm] = useState({ name: "", base_url: "" });
  const [rotatingCredentialId, setRotatingCredentialId] = useState<string | null>(null);
  const [rotateSecret, setRotateSecret] = useState("");
  const [notice, setNotice] = useState<string | null>(null);

  const [profileForm, setProfileForm] = useState(DEFAULT_PROFILE_FORM);
  const [showProfileForm, setShowProfileForm] = useState(false);
  const [editingProfileId, setEditingProfileId] = useState<string | null>(null);

  /**
   * Live test outcomes belong to this page view only — never to storage,
   * the URL or the server. A result also stops being trustworthy the
   * moment its profile or its credential changes, so it is dropped then.
   */
  const [testResults, setTestResults] = useState<Record<string, ModelProfileTestResult>>({});
  const [testingProfileId, setTestingProfileId] = useState<string | null>(null);

  // Every form, selection and confirmation resets when the session
  // generation changes (workspace switch, sign-in, sign-out).
  useEffect(() => {
    setCredentialForm(DEFAULT_CREDENTIAL_FORM);
    setShowCredentialForm(false);
    setEditingCredentialId(null);
    setEditCredentialForm({ name: "", base_url: "" });
    setRotatingCredentialId(null);
    setRotateSecret("");
    setNotice(null);
    setProfileForm(DEFAULT_PROFILE_FORM);
    setShowProfileForm(false);
    setEditingProfileId(null);
    setTestResults({});
    setTestingProfileId(null);
  }, [sessionId]);

  if (!connected) {
    return (
      <SettingsLayout active="/settings/models">
        <SessionRequired contextKey="session.context.models" />
      </SettingsLayout>
    );
  }

  const credentialList = credentials.data ?? [];
  const profileList = profiles.data ?? [];

  function credentialName(credentialId: string): string {
    const credential = credentialList.find((item) => item.id === credentialId);
    return credential ? `${credential.name} (${credential.provider})` : t("common.unknown");
  }

  /** Drops one profile's result — it predates the change being saved. */
  function forgetProfileTest(profileId: string) {
    setTestResults((current) => {
      if (!(profileId in current)) return current;
      const next = { ...current };
      delete next[profileId];
      return next;
    });
  }

  /** A credential edit or rotation invalidates every profile using it. */
  function forgetCredentialTests(credentialId: string) {
    const affected = new Set(
      profileList
        .filter((profile) => profile.provider_credential_id === credentialId)
        .map((profile) => profile.id),
    );
    if (affected.size === 0) return;
    setTestResults((current) => {
      const next: Record<string, ModelProfileTestResult> = {};
      for (const [profileId, result] of Object.entries(current)) {
        if (!affected.has(profileId)) next[profileId] = result;
      }
      return next;
    });
  }

  /**
   * The server performs the check; the browser only renders what it
   * returns. An HTTP failure stays an HTTP failure — it is never
   * presented as an "unavailable" health verdict.
   */
  async function runProfileTest(profileId: string) {
    if (!manageProfiles) return;
    setNotice(null);
    forgetProfileTest(profileId);
    setTestingProfileId(profileId);
    const result = await testMutation.run((auth) => testModelProfile(auth, profileId));
    setTestingProfileId(null);
    if (result) setTestResults((current) => ({ ...current, [profileId]: result }));
  }

  async function submitCredential(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setNotice(null);
    const result = await credentialMutation.run((auth) =>
      createProviderCredential(auth, {
        provider: credentialForm.provider.trim(),
        name: credentialForm.name.trim(),
        secret: credentialForm.secret,
        base_url: credentialForm.base_url.trim() || null,
      }),
    );
    if (result) {
      // The secret leaves the form the moment it is accepted.
      setCredentialForm(DEFAULT_CREDENTIAL_FORM);
      setShowCredentialForm(false);
      setNotice(t("settings.models.credentialCreated"));
      credentials.reload();
    }
  }

  async function submitCredentialEdit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editingCredentialId) return;
    setNotice(null);
    const credentialId = editingCredentialId;
    const result = await credentialMutation.run((auth) =>
      patchProviderCredential(auth, credentialId, {
        name: editCredentialForm.name.trim(),
        base_url: editCredentialForm.base_url.trim() || null,
      }),
    );
    if (result) {
      setEditingCredentialId(null);
      setNotice(t("settings.models.credentialUpdated"));
      forgetCredentialTests(credentialId);
      credentials.reload();
    }
  }

  async function toggleCredential(credential: ProviderCredential) {
    setNotice(null);
    const result = await credentialMutation.run((auth) =>
      patchProviderCredential(auth, credential.id, { enabled: !credential.enabled }),
    );
    if (result) {
      forgetCredentialTests(credential.id);
      credentials.reload();
    }
  }

  async function submitRotate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!rotatingCredentialId || !rotateSecret) return;
    setNotice(null);
    const credentialId = rotatingCredentialId;
    const secret = rotateSecret;
    const result = await credentialMutation.run((auth) =>
      rotateProviderCredentialSecret(auth, credentialId, secret),
    );
    // Clear the secret input whatever the outcome — it is never retained.
    setRotateSecret("");
    if (result) {
      setRotatingCredentialId(null);
      setNotice(t("settings.models.secretRotated"));
      forgetCredentialTests(credentialId);
      credentials.reload();
    }
  }

  async function submitProfile(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setNotice(null);
    const profileId = editingProfileId;
    // Capability keys the server already holds are carried through, so
    // editing temperature never silently clears the rest of the map.
    const existing = profileId
      ? profileList.find((item) => item.id === profileId)?.capabilities
      : null;
    const body = {
      provider_credential_id: profileForm.provider_credential_id,
      model: profileForm.model.trim(),
      temperature: Number(profileForm.temperature),
      max_tokens: Number(profileForm.max_tokens),
      timeout_seconds: Number(profileForm.timeout_seconds),
      fallback_profile_id: profileForm.fallback_profile_id || null,
      capabilities: buildModelCapabilities(
        {
          tool_calling: profileForm.tool_calling,
          streaming: profileForm.streaming,
          structured_output: profileForm.structured_output,
          vision: profileForm.vision,
        },
        profileForm.max_context_tokens,
        existing,
      ),
    };
    const result = await profileMutation.run((auth) =>
      profileId ? patchModelProfile(auth, profileId, body) : createModelProfile(auth, body),
    );
    if (result) {
      setProfileForm(DEFAULT_PROFILE_FORM);
      setShowProfileForm(false);
      setEditingProfileId(null);
      setNotice(profileId ? t("settings.models.profileUpdated") : t("settings.models.profileCreated"));
      if (profileId) forgetProfileTest(profileId);
      profiles.reload();
    }
  }

  async function toggleProfile(profile: ModelProfile) {
    setNotice(null);
    const result = await profileMutation.run((auth) =>
      patchModelProfile(auth, profile.id, { enabled: !profile.enabled }),
    );
    if (result) {
      forgetProfileTest(profile.id);
      profiles.reload();
    }
  }

  function startProfileEdit(profile: ModelProfile) {
    setEditingProfileId(profile.id);
    setShowProfileForm(true);
    const capabilities = profile.capabilities ?? {};
    const maxContext = capabilities.max_context_tokens;
    setProfileForm({
      provider_credential_id: profile.provider_credential_id,
      model: profile.model,
      temperature: String(numberValue(profile.temperature)),
      max_tokens: String(profile.max_tokens),
      timeout_seconds: String(numberValue(profile.timeout_seconds)),
      fallback_profile_id: profile.fallback_profile_id ?? "",
      // Declared capabilities are read back verbatim: only an explicit
      // `true` counts, matching how the backend reads the same map.
      tool_calling: capabilities.tool_calling === true,
      streaming: capabilities.streaming === true,
      structured_output: capabilities.structured_output === true,
      vision: capabilities.vision === true,
      max_context_tokens: typeof maxContext === "number" ? String(maxContext) : "",
    });
  }

  const credentialMissingHint = missingFieldsHint(
    [
      !credentialForm.provider.trim() && t("settings.models.provider"),
      !credentialForm.name.trim() && t("settings.models.name"),
      !credentialForm.secret && t("settings.models.apiKey"),
    ].filter((field): field is string => Boolean(field)),
  );
  const profileMissingHint = missingFieldsHint(
    [
      !profileForm.provider_credential_id && t("settings.models.providerCredential"),
      !profileForm.model.trim() && t("settings.models.model"),
      !profileForm.max_tokens && t("settings.models.maxTokens"),
    ].filter((field): field is string => Boolean(field)),
  );

  return (
    <SettingsLayout active="/settings/models">

      {notice && <p className="inline-notice" role="status">{notice}</p>}

      {/* ---------- Provider credentials ---------- */}
      <Panel
        ariaLabel={t("settings.models.providers")}
        title={t("settings.models.providers")}
        actions={manageCredentials && (
          <button
            type="button"
            className="button button-primary"
            aria-expanded={showCredentialForm}
            aria-controls={showCredentialForm ? "add-provider" : undefined}
            onClick={() => {
              setShowCredentialForm((value) => !value);
              setCredentialForm(DEFAULT_CREDENTIAL_FORM);
            }}
          >
            {t("settings.models.addProvider")}
          </button>
        )}
      >
        <p className="state-hint">{t("settings.models.secretNote")}</p>

        {manageCredentials && showCredentialForm && (
          <form id="add-provider" className="eval-form" onSubmit={submitCredential} aria-labelledby="add-provider-title" aria-busy={credentialMutation.pending} noValidate>
            <h3 className="eval-form-title" id="add-provider-title">{t("settings.models.addProvider")}</h3>
            <div className="form-grid">
              <label>
                {t("settings.models.provider")}
                <Select
                  value={credentialForm.provider}
                  onChange={(next) => {
                    setCredentialForm((form) => ({
                      ...form,
                      provider: next,
                      base_url: nextBaseUrl(form.base_url, next),
                    }));
                  }}
                  placeholder={t("settings.models.providerPlaceholder")}
                  options={PROVIDER_OPTIONS.map((option) => ({ value: option.value, label: t(option.labelKey) }))}
                />
              </label>
              <label>
                {t("settings.models.name")}
                <input
                  value={credentialForm.name}
                  onChange={(event) => setCredentialForm((form) => ({ ...form, name: event.target.value }))}
                />
              </label>
              <label>
                {t("settings.models.baseUrl")}
                <input
                  value={credentialForm.base_url}
                  onChange={(event) =>
                    setCredentialForm((form) => ({ ...form, base_url: event.target.value }))
                  }
                  placeholder={t("settings.models.baseUrlPlaceholder")}
                  spellCheck={false}
                />
                <span className="state-hint">
                  {credentialForm.provider === "openai-compatible"
                    ? t("settings.models.baseUrlRequiredHint")
                    : t("settings.models.baseUrlAutoHint")}
                </span>
              </label>
              <label>
                {t("settings.models.apiKey")}
                <input
                  type="password"
                  autoComplete="off"
                  value={credentialForm.secret}
                  onChange={(event) => setCredentialForm((form) => ({ ...form, secret: event.target.value }))}
                />
              </label>
            </div>
            <InlineError error={credentialMutation.error} fallback={t("errors.requestFailed")} />
            {!credentialMutation.pending && credentialMissingHint && (
              <p className="state-hint" role="status">
                {credentialMissingHint}
              </p>
            )}
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={
                  credentialMutation.pending ||
                  !credentialForm.provider.trim() ||
                  !credentialForm.name.trim() ||
                  !credentialForm.secret
                }
              >
                {t("settings.models.addProvider")}
              </button>
              <button
                type="button"
                className="button button-ghost"
                onClick={() => setShowCredentialForm(false)}
              >
                {t("session.cancel")}
              </button>
            </div>
          </form>
        )}

        {credentials.error && (
          <ErrorState
            code={credentials.error.code}
            message={credentials.error.message || t("errors.loadProviders")}
            hint={errorHintKey(credentials.error) ? t(errorHintKey(credentials.error)!) : undefined}
            onRetry={credentials.reload}
          />
        )}
        {credentials.loading && !credentials.error && <LoadingState />}
        {credentials.loaded && !credentials.error && credentialList.length === 0 && (
          <EmptyState title={t("settings.models.noProviders")} hint={manageCredentials ? t("settings.models.noProvidersHint") : undefined} />
        )}

        {credentialList.length > 0 && (
          <div className="data-table">
            <table>
              <thead>
                <tr>
                  <th scope="col">{t("settings.models.name")}</th>
                  <th scope="col">{t("settings.models.provider")}</th>
                  <th scope="col">{t("settings.models.baseUrl")}</th>
                  <th scope="col">{t("settings.models.status")}</th>
                  {manageCredentials && <th scope="col">{t("settings.models.actions")}</th>}
                </tr>
              </thead>
              <tbody>
                {credentialList.map((credential) => (
                  <tr key={credential.id}>
                    <td data-label={t("settings.models.name")}>{credential.name}</td>
                    <td data-label={t("settings.models.provider")}>
                      <code>{credential.provider}</code>
                    </td>
                    <td data-label={t("settings.models.baseUrl")}>
                      {credential.base_url ? <TechnicalDetails summary={t("settings.models.baseUrl")} value={credential.base_url} /> : t("common.none")}
                    </td>
                    <td data-label={t("settings.models.status")}>
                      <StatusBadge
                        status={credential.enabled ? "ENABLED" : "DISABLED"}
                        tone={credential.enabled ? "success" : "neutral"}
                        label={credential.enabled ? t("common.enabled") : t("common.disabled")}
                      />
                    </td>
                    {manageCredentials && <td data-label={t("settings.models.actions")}>
                      <div className="approval-actions">
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => {
                            setEditingCredentialId(credential.id);
                            setEditCredentialForm({
                              name: credential.name,
                              base_url: credential.base_url ?? "",
                            });
                          }}
                        >
                          {t("common.edit")}
                        </button>
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => void toggleCredential(credential)}
                          disabled={credentialMutation.pending}
                        >
                          {credential.enabled ? t("common.disable") : t("common.enable")}
                        </button>
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => {
                            setRotatingCredentialId(credential.id);
                            setRotateSecret("");
                          }}
                        >
                          {t("settings.models.rotate")}
                        </button>
                      </div>
                    </td>}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {manageCredentials && editingCredentialId && (
          <form id="edit-provider" className="eval-form" onSubmit={submitCredentialEdit} aria-labelledby="edit-provider-title" aria-busy={credentialMutation.pending} noValidate>
            <h3 className="eval-form-title" id="edit-provider-title">
              {t("settings.models.editProvider")} · {credentialName(editingCredentialId)}
            </h3>
            <div className="form-grid">
              <label>
                {t("settings.models.name")}
                <input
                  value={editCredentialForm.name}
                  onChange={(event) =>
                    setEditCredentialForm((form) => ({ ...form, name: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("settings.models.baseUrl")}
                <input
                  value={editCredentialForm.base_url}
                  onChange={(event) =>
                    setEditCredentialForm((form) => ({ ...form, base_url: event.target.value }))
                  }
                  spellCheck={false}
                />
              </label>
            </div>
            <div className="form-actions">
              <button type="submit" className="button button-primary" disabled={credentialMutation.pending}>
                {t("common.save")}
              </button>
              <button
                type="button"
                className="button button-ghost"
                onClick={() => setEditingCredentialId(null)}
              >
                {t("session.cancel")}
              </button>
            </div>
          </form>
        )}

        {manageCredentials && rotatingCredentialId && (
          <form id="rotate-provider" className="eval-form" onSubmit={submitRotate} aria-labelledby="rotate-provider-title" aria-busy={credentialMutation.pending} noValidate>
            <h3 className="eval-form-title" id="rotate-provider-title">
              {t("settings.models.rotate")} · {credentialName(rotatingCredentialId)}
            </h3>
            <label>
              {t("settings.models.newApiKey")}
              <input
                type="password"
                autoComplete="off"
                value={rotateSecret}
                onChange={(event) => setRotateSecret(event.target.value)}
              />
            </label>
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={credentialMutation.pending || !rotateSecret}
              >
                {t("settings.models.rotate")}
              </button>
              <button
                type="button"
                className="button button-ghost"
                onClick={() => {
                  setRotatingCredentialId(null);
                  setRotateSecret("");
                }}
              >
                {t("session.cancel")}
              </button>
            </div>
          </form>
        )}
      </Panel>

      {/* ---------- Model profiles ---------- */}
      <Panel
        ariaLabel={t("settings.models.profiles")}
        title={t("settings.models.profiles")}
        actions={manageProfiles && (
          <button
            type="button"
            className="button button-primary"
            aria-expanded={showProfileForm}
            aria-controls={showProfileForm ? "model-profile" : undefined}
            onClick={() => {
              setShowProfileForm((value) => !value);
              setEditingProfileId(null);
              setProfileForm(DEFAULT_PROFILE_FORM);
            }}
            disabled={credentialList.length === 0}
          >
            {t("settings.models.addProfile")}
          </button>
        )}
      >
        {manageProfiles && credentialList.length === 0 && !credentials.loading && (
          <p className="state-hint">{t("settings.models.profileNeedsProvider")}</p>
        )}

        {manageProfiles && showProfileForm && (
          <form id="model-profile" className="eval-form" onSubmit={submitProfile} aria-labelledby="model-profile-title" aria-busy={profileMutation.pending} noValidate>
            <h3 className="eval-form-title" id="model-profile-title">
              {editingProfileId ? t("settings.models.editProfile") : t("settings.models.addProfile")}
            </h3>
            <div className="form-grid">
              <label>
                {t("settings.models.providerCredential")}
                <Select
                  value={profileForm.provider_credential_id}
                  onChange={(next) => setProfileForm((form) => ({ ...form, provider_credential_id: next }))}
                  placeholder={t("settings.models.selectCredential")}
                  options={credentialList.map((credential) => ({
                    value: credential.id,
                    label: `${credential.name} (${credential.provider})`,
                  }))}
                />
              </label>
              <label>
                {t("settings.models.model")}
                <input
                  value={profileForm.model}
                  onChange={(event) => setProfileForm((form) => ({ ...form, model: event.target.value }))}
                  spellCheck={false}
                />
              </label>
              <label>
                {t("settings.models.temperature")}
                <input
                  type="number"
                  step="0.1"
                  min="0"
                  value={profileForm.temperature}
                  onChange={(event) =>
                    setProfileForm((form) => ({ ...form, temperature: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("settings.models.maxTokens")}
                <input
                  type="number"
                  min="1"
                  value={profileForm.max_tokens}
                  onChange={(event) => setProfileForm((form) => ({ ...form, max_tokens: event.target.value }))}
                />
              </label>
              <label>
                {t("settings.models.timeout")}
                <input
                  type="number"
                  min="1"
                  step="0.5"
                  value={profileForm.timeout_seconds}
                  onChange={(event) =>
                    setProfileForm((form) => ({ ...form, timeout_seconds: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("settings.models.fallback")}
                <Select
                  value={profileForm.fallback_profile_id}
                  onChange={(next) => setProfileForm((form) => ({ ...form, fallback_profile_id: next }))}
                  placeholder={t("settings.models.noFallback")}
                  options={profileList
                    .filter((profile) => profile.id !== editingProfileId)
                    .map((profile) => ({ value: profile.id, label: profile.model }))}
                />
              </label>
              <label>
                {t("settings.models.maxContextTokens")}
                <input
                  type="number"
                  min="1"
                  step="1"
                  value={profileForm.max_context_tokens}
                  onChange={(event) =>
                    setProfileForm((form) => ({ ...form, max_context_tokens: event.target.value }))
                  }
                  placeholder={t("settings.models.maxContextTokensPlaceholder")}
                />
              </label>
            </div>
            <fieldset className="capability-fieldset">
              <legend>{t("settings.models.capabilities")}</legend>
              <p className="state-hint">{t("settings.models.capabilityHint")}</p>
              <div className="capability-options">
                {BOOLEAN_CAPABILITIES.map((capability) => (
                  <label className="checkbox-label" key={capability}>
                    <input
                      type="checkbox"
                      checked={profileForm[capability]}
                      onChange={(event) =>
                        setProfileForm((form) => ({ ...form, [capability]: event.target.checked }))
                      }
                    />
                    {t(CAPABILITY_LABEL[capability])}
                  </label>
                ))}
              </div>
            </fieldset>
            {!validMaxContextTokens(profileForm.max_context_tokens) && (
              <p className="state-hint">{t("settings.models.maxContextTokensInvalid")}</p>
            )}
            <InlineError error={profileMutation.error} fallback={t("errors.requestFailed")} />
            {!profileMutation.pending && profileMissingHint && (
              <p className="state-hint" role="status">
                {profileMissingHint}
              </p>
            )}
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={
                  profileMutation.pending ||
                  !profileForm.provider_credential_id ||
                  !profileForm.model.trim() ||
                  !profileForm.max_tokens ||
                  !validMaxContextTokens(profileForm.max_context_tokens)
                }
              >
                {editingProfileId ? t("common.save") : t("settings.models.addProfile")}
              </button>
              <button
                type="button"
                className="button button-ghost"
                onClick={() => {
                  setShowProfileForm(false);
                  setEditingProfileId(null);
                }}
              >
                {t("session.cancel")}
              </button>
            </div>
          </form>
        )}

        {profiles.error && (
          <ErrorState
            code={profiles.error.code}
            message={profiles.error.message || t("errors.loadProfiles")}
            hint={errorHintKey(profiles.error) ? t(errorHintKey(profiles.error)!) : undefined}
            onRetry={profiles.reload}
          />
        )}
        {profiles.loading && !profiles.error && <LoadingState />}
        {profiles.loaded && !profiles.error && profileList.length === 0 && (
          <EmptyState title={t("settings.models.noProfiles")} hint={manageProfiles ? t("settings.models.noProfilesHint") : undefined} />
        )}

        {manageProfiles && profileList.length > 0 && <p className="state-hint">{t("settings.models.testHint")}</p>}
        {/* A failed request stays a request failure; it is never rendered
            as a health verdict, which only the backend may produce. */}
        <InlineError error={testMutation.error} fallback={t("errors.requestFailed")} />

        {profileList.length > 0 && (
          <div className="data-table">
            <table>
              <thead>
                <tr>
                  <th scope="col">{t("settings.models.model")}</th>
                  <th scope="col">{t("settings.models.providerCredential")}</th>
                  <th scope="col">{t("settings.models.capabilities")}</th>
                  <th scope="col">{t("settings.models.status")}</th>
                  <th scope="col">{t("settings.models.testResult")}</th>
                  {manageProfiles && <th scope="col">{t("settings.models.actions")}</th>}
                </tr>
              </thead>
              <tbody>
                {profileList.map((profile) => (
                  <tr key={profile.id}>
                    <td data-label={t("settings.models.model")}>
                      <span>{profile.model}</span>
                    </td>
                    <td data-label={t("settings.models.providerCredential")}>
                      {credentialName(profile.provider_credential_id)}
                    </td>
                    <td data-label={t("settings.models.capabilities")}>
                      <CapabilityList capabilities={profile.capabilities} />
                    </td>
                    <td data-label={t("settings.models.status")}>
                      <StatusBadge
                        status={profile.enabled ? "ENABLED" : "DISABLED"}
                        tone={profile.enabled ? "success" : "neutral"}
                        label={profile.enabled ? t("common.enabled") : t("common.disabled")}
                      />
                    </td>
                    <td data-label={t("settings.models.testResult")}>
                      {testingProfileId === profile.id ? (
                        <span className="muted" role="status">{t("settings.models.testing")}</span>
                      ) : (
                        <TestResultCell result={testResults[profile.id]} />
                      )}
                    </td>
                    {manageProfiles && <td data-label={t("settings.models.actions")}>
                      <div className="approval-actions">
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => startProfileEdit(profile)}
                        >
                          {t("common.edit")}
                        </button>
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => void toggleProfile(profile)}
                          disabled={profileMutation.pending}
                        >
                          {profile.enabled ? t("common.disable") : t("common.enable")}
                        </button>
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => void runProfileTest(profile.id)}
                          disabled={testMutation.pending}
                        >
                          {testingProfileId === profile.id
                            ? t("settings.models.testing")
                            : t("settings.models.test")}
                        </button>
                      </div>
                    </td>}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </SettingsLayout>
  );
}

/**
 * Presents the test verdict first and keeps the diagnostic identifier available.
 */
function TestResultCell({ result }: { result: ModelProfileTestResult | undefined }) {
  const { t, errorText } = useI18n();
  if (!result) return <span className="muted">{t("common.none")}</span>;
  return (
    <div className="approval-chips">
      <StatusBadge
        status={result.status.toUpperCase()}
        tone={TEST_STATUS_TONE[result.status]}
        label={t(TEST_STATUS_LABEL[result.status])}
      />
      {result.failure_code && (
        <div className="diagnostic-note">
          <p>{errorText(result.failure_code, t("errors.requestFailed"))}</p>
          <TechnicalDetails value={{ failure_code: result.failure_code }} />
        </div>
      )}
      <span className="muted">{t("settings.models.latencyMs", { ms: Math.round(result.latency_ms) })}</span>
    </div>
  );
}

/**
 * Read-only projection of the server-owned capability map. Boolean
 * capabilities render as reader-facing chips instead of the raw `key=value`
 * pairs the map itself is made of; unknown future keys keep their raw form
 * rather than being silently dropped.
 */
function CapabilityList({ capabilities }: { capabilities: Record<string, unknown> | null | undefined }) {
  const { t, formatCount } = useI18n();
  const entries = Object.entries(capabilities ?? {});
  if (entries.length === 0) return <span className="muted">{t("common.none")}</span>;
  return (
    <span className="approval-chips">
      {entries.map(([key, value]) => {
        const labelKey = CAPABILITY_LABEL[key as BooleanCapability];
        if (labelKey) {
          const supported = value === true;
          return (
            <span key={key} className={supported ? "capability-chip" : "capability-chip capability-chip-off"}>
              {t(labelKey)}
              {supported ? "" : ` · ${t("settings.models.capabilityUnsupported")}`}
            </span>
          );
        }
        if (key === "max_context_tokens" && typeof value === "number" && Number.isFinite(value)) {
          return (
            <span key={key} className="capability-chip">
              {t("settings.models.contextTokensLabel", { count: formatCount(value) })}
            </span>
          );
        }
        return (
          <code key={key}>
            {key}={String(value)}
          </code>
        );
      })}
    </span>
  );
}
