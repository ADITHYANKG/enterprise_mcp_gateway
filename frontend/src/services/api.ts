import type {
  AgentRun,
  Approval,
  AuditLog,
  ErrorEnvelope,
  Execution,
  Json,
  JsonObject,
  McpServer,
  Metrics,
  Page,
  PermissionEffect,
  Prompt,
  Resource,
  Role,
  ServerAccess,
  ServerCreate,
  ServerHealth,
  ServerUpdate,
  SyncReport,
  TokenResponse,
  Tool,
  ToolExecuteResponse,
  ToolUpdate,
  User,
  UserCreate,
  UserGrants,
  UserUpdate,
} from "../types/api";
import type { Liveness } from "../types/health";

// Always relative: in development Vite proxies to the gateway, in production
// the reverse proxy serving the dashboard does. No origin is baked into the bundle.
const API = "/api/v1";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly code: string = "error",
    readonly details: Json | undefined = undefined,
    readonly requestId: string | null = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return "Unexpected error";
}

// --- token storage ---------------------------------------------------------
//
// The access token lives in memory only. The backend returns the refresh token
// in the response body (not as an HttpOnly cookie), so to survive a page reload
// it has to be kept somewhere script-readable. sessionStorage is the narrowest
// option: it is per-tab and cleared when the tab closes. Trade-off: script
// running in this origin (i.e. an XSS) could read it; that is mitigated by the
// token being single-use and rotated, with reuse revoking the whole family
// server-side, and by this app never rendering server text as HTML.
// Being per-tab also means two tabs never race to spend the same single-use token.

const REFRESH_KEY = "mcpgw.refresh_token";

let accessToken: string | null = null;
let memoryRefreshToken: string | null = null;

function storage(): Storage | null {
  try {
    return typeof sessionStorage === "undefined" ? null : sessionStorage;
  } catch {
    return null;
  }
}

function getRefreshToken(): string | null {
  return storage()?.getItem(REFRESH_KEY) ?? memoryRefreshToken;
}

function setTokens(tokens: TokenResponse | null): void {
  accessToken = tokens?.access_token ?? null;
  memoryRefreshToken = tokens?.refresh_token ?? null;
  const store = storage();
  if (!store) return;
  if (tokens) store.setItem(REFRESH_KEY, tokens.refresh_token);
  else store.removeItem(REFRESH_KEY);
}

export const hasStoredSession = (): boolean => getRefreshToken() !== null;

type Listener = () => void;
const expiryListeners = new Set<Listener>();

/** Called when the session can no longer be refreshed and the user must log in again. */
export function onSessionExpired(listener: Listener): () => void {
  expiryListeners.add(listener);
  return () => expiryListeners.delete(listener);
}

// --- transport -------------------------------------------------------------

type Query = Record<string, string | number | boolean | null | undefined>;

interface RequestOptions {
  body?: unknown;
  query?: Query;
  signal?: AbortSignal;
  /** Send without credentials and never attempt a refresh (login, refresh itself). */
  anonymous?: boolean;
}

function buildUrl(path: string, query?: Query): string {
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

async function toApiError(response: Response): Promise<ApiError> {
  let message = `Request failed with status ${response.status}`;
  let code = "error";
  let details: Json | undefined;
  let requestId: string | null = response.headers.get("X-Request-ID");
  try {
    const body = (await response.json()) as Partial<ErrorEnvelope>;
    if (body.error) {
      message = body.error.message ?? message;
      code = body.error.code ?? code;
      details = body.error.details;
      requestId = body.error.request_id ?? requestId;
    }
  } catch {
    // Not JSON (e.g. a proxy error page); keep the generic message.
  }
  return new ApiError(response.status, message, code, details, requestId);
}

function send(method: string, path: string, options: RequestOptions): Promise<Response> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (!options.anonymous && accessToken) headers.Authorization = `Bearer ${accessToken}`;
  return fetch(buildUrl(path, options.query), {
    method,
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    signal: options.signal,
  });
}

let refreshInFlight: Promise<boolean> | null = null;

/**
 * Exchange the refresh token for a new pair. Single-flight: refresh tokens are
 * single-use and the server treats reuse as theft, so concurrent 401s must
 * share one refresh call rather than each presenting the same token.
 */
export function refreshSession(): Promise<boolean> {
  refreshInFlight ??= (async () => {
    const token = getRefreshToken();
    if (!token) return false;
    try {
      const response = await send("POST", `${API}/auth/refresh`, {
        body: { refresh_token: token },
        anonymous: true,
      });
      if (!response.ok) {
        // 401: the token is spent, revoked or expired. Anything else (429, 5xx)
        // is transient: keep the token so a later attempt can succeed.
        if (response.status === 401) setTokens(null);
        return false;
      }
      setTokens((await response.json()) as TokenResponse);
      return true;
    } catch {
      return false;
    }
  })().finally(() => {
    refreshInFlight = null;
  });
  return refreshInFlight;
}

async function request<T>(method: string, path: string, options: RequestOptions = {}): Promise<T> {
  let response = await send(method, path, options);
  if (response.status === 401 && !options.anonymous) {
    if (await refreshSession()) {
      response = await send(method, path, options); // retried once only
    }
    if (response.status === 401) {
      if (!hasStoredSession()) {
        accessToken = null;
        expiryListeners.forEach((listener) => listener());
      }
      throw await toApiError(response);
    }
  }
  if (!response.ok) throw await toApiError(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

const get = <T>(path: string, query?: Query, signal?: AbortSignal) =>
  request<T>("GET", path, { query, signal });
const post = <T>(path: string, body: unknown = {}) => request<T>("POST", path, { body });

// --- endpoints -------------------------------------------------------------

export interface PageParams {
  limit?: number;
  offset?: number;
}

export const api = {
  liveness: (signal?: AbortSignal) => request<Liveness>("GET", "/health/live", { signal, anonymous: true }),

  // auth
  async login(email: string, password: string): Promise<void> {
    const tokens = await request<TokenResponse>("POST", `${API}/auth/login`, {
      body: { email, password },
      anonymous: true,
    });
    setTokens(tokens);
  },
  async logout(): Promise<void> {
    const token = getRefreshToken();
    setTokens(null);
    if (!token) return;
    try {
      await request<void>("POST", `${API}/auth/logout`, {
        body: { refresh_token: token },
        anonymous: true,
      });
    } catch {
      // Local state is already cleared; the server-side token simply expires.
    }
  },
  me: () => get<User>(`${API}/auth/me`),

  // users
  roles: () => get<Role[]>(`${API}/roles`),
  users: (params: PageParams = {}) => get<Page<User>>(`${API}/users`, { ...params }),
  createUser: (body: UserCreate) => post<User>(`${API}/users`, body),
  updateUser: (id: string, body: UserUpdate) =>
    request<User>("PATCH", `${API}/users/${id}`, { body }),
  userGrants: (id: string) => get<UserGrants>(`${API}/users/${id}/permissions`),
  setServerGrant: (userId: string, serverId: string, access_level: ServerAccess) =>
    request<void>("PUT", `${API}/users/${userId}/servers/${serverId}`, { body: { access_level } }),
  removeServerGrant: (userId: string, serverId: string) =>
    request<void>("DELETE", `${API}/users/${userId}/servers/${serverId}`),
  setToolGrant: (userId: string, toolId: string, effect: PermissionEffect) =>
    request<void>("PUT", `${API}/users/${userId}/tools/${toolId}`, { body: { effect } }),
  removeToolGrant: (userId: string, toolId: string) =>
    request<void>("DELETE", `${API}/users/${userId}/tools/${toolId}`),

  // servers
  servers: (signal?: AbortSignal) => get<McpServer[]>(`${API}/servers`, undefined, signal),
  createServer: (body: ServerCreate) => post<McpServer>(`${API}/servers`, body),
  updateServer: (id: string, body: ServerUpdate) =>
    request<McpServer>("PATCH", `${API}/servers/${id}`, { body }),
  deleteServer: (id: string) => request<void>("DELETE", `${API}/servers/${id}`),
  serverAction: (id: string, action: "enable" | "disable" | "connect" | "disconnect") =>
    post<McpServer>(`${API}/servers/${id}/${action}`),
  refreshServer: (id: string) => post<SyncReport>(`${API}/servers/${id}/refresh`),
  serverHealth: (id: string) => get<ServerHealth>(`${API}/servers/${id}/health`),

  // tools, resources, prompts
  tools: (
    params: PageParams & {
      server_id?: string;
      search?: string;
      enabled?: boolean;
      available?: boolean;
    } = {},
    signal?: AbortSignal,
  ) => get<Page<Tool>>(`${API}/tools`, { ...params }, signal),
  tool: (id: string) => get<Tool>(`${API}/tools/${id}`),
  updateTool: (id: string, body: ToolUpdate) =>
    request<Tool>("PATCH", `${API}/tools/${id}`, { body }),
  /** 200 → executed (inspect result.status); 202 → approval_required. */
  executeTool: (id: string, args: JsonObject) =>
    post<ToolExecuteResponse>(`${API}/tools/${id}/execute`, { arguments: args }),
  resources: (server_id?: string) => get<Resource[]>(`${API}/resources`, { server_id }),
  readResource: (id: string, uri?: string) =>
    post<{ contents: JsonObject[] }>(`${API}/resources/${id}/read`, uri ? { uri } : {}),
  prompts: (server_id?: string) => get<Prompt[]>(`${API}/prompts`, { server_id }),
  getPrompt: (id: string, args: Record<string, string>) =>
    post<{ description?: string | null; messages: JsonObject[] }>(`${API}/prompts/${id}/get`, {
      arguments: args,
    }),

  // activity
  executions: (
    params: PageParams & { status?: string; server_id?: string; tool_id?: string } = {},
    signal?: AbortSignal,
  ) => get<Page<Execution>>(`${API}/executions`, { ...params }, signal),
  execution: (id: string) => get<Execution>(`${API}/executions/${id}`),
  approvals: (params: PageParams & { status?: string } = {}, signal?: AbortSignal) =>
    get<Page<Approval>>(`${API}/approvals`, { ...params }, signal),
  decideApproval: (id: string, action: "approve" | "reject", comment: string) =>
    post<Approval>(`${API}/approvals/${id}/${action}`, comment ? { comment } : {}),
  auditLogs: (
    params: PageParams & { action?: string; outcome?: string } = {},
    signal?: AbortSignal,
  ) => get<Page<AuditLog>>(`${API}/audit-logs`, { ...params }, signal),
  metrics: (signal?: AbortSignal) => get<Metrics>(`${API}/metrics/summary`, undefined, signal),

  // agent
  runAgent: (message: string) => post<AgentRun>(`${API}/agent/runs`, { message }),
  agentRun: (threadId: string) =>
    get<AgentRun>(`${API}/agent/runs/${encodeURIComponent(threadId)}`),
};

/** Test hook: reset module state between cases. */
export function _resetForTests(tokens: TokenResponse | null = null): void {
  setTokens(tokens);
  refreshInFlight = null;
  expiryListeners.clear();
}
