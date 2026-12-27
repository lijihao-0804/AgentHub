import { publicApiRequest } from "@/lib/api/client";

/**
 * Auth client for the frozen M7.5-A contract.
 *
 * The access token returned here is handed to the in-memory session
 * provider and is never written to storage, cookies or the URL. The
 * refresh token is owned by the backend as an HttpOnly cookie; every
 * call below travels with `credentials: "include"` so that cookie is
 * sent and set, but JavaScript never reads it.
 */

const AUTH_BASE = "/api/v1/auth";
const REFRESH_LOCK = "agenthub.auth.refresh";
let refreshInFlight: Promise<AuthSessionResponse> | null = null;
let localQueue = Promise.resolve();

// All four endpoints replace or clear the same HttpOnly cookie. Serialize the
// HTTP exchanges (including Set-Cookie), not just the React state updates.
function withCookieLock<T>(exchange: () => Promise<T>): Promise<T> {
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  if (locks) return locks.request(REFRESH_LOCK, exchange);
  // Browsers without Web Locks can still serialize this tab's requests.
  const result = localQueue.then(exchange);
  localQueue = result.then(() => undefined, () => undefined);
  return result;
}

function changeSession<T>(action: "login" | "register" | "logout", body: object): Promise<T> {
  // Do not let a later refresh join the exchange before this identity boundary.
  refreshInFlight = null;
  return withCookieLock(() => publicApiRequest<T>(`${AUTH_BASE}/${action}`, { method: "POST", body }));
}

export type AuthSessionResponse = {
  user_id: string;
  access_token: string;
  expires_in?: number | null;
};

export type RegisterInput = {
  email: string;
  password: string;
};

export type LoginInput = {
  email: string;
  password: string;
};

export function register(input: RegisterInput): Promise<AuthSessionResponse> {
  return changeSession("register", { email: input.email, password: input.password });
}

export function login(input: LoginInput): Promise<AuthSessionResponse> {
  return changeSession("login", { email: input.email, password: input.password });
}

/**
 * Exchanges the HttpOnly refresh cookie for a fresh access token. A 401
 * here is the normal "no session yet" answer, not an API failure, and
 * callers present it as UNAUTHENTICATED rather than an error state.
 */
export function refresh(): Promise<AuthSessionResponse> {
  if (refreshInFlight) return refreshInFlight;

  const exchange = () => publicApiRequest<AuthSessionResponse>(`${AUTH_BASE}/refresh`, {
    method: "POST", body: {},
  });
  // Same-origin tabs share one rotating cookie. Start the network request only
  // after the previous tab's response (including Set-Cookie) has completed.
  // Each tab obtains its own access token without putting it in shared storage.
  const result = withCookieLock(exchange).finally(() => {
    if (refreshInFlight === result) refreshInFlight = null;
  });
  refreshInFlight = result;
  return result;
}

export function logout(): Promise<unknown> {
  return changeSession("logout", {});
}
