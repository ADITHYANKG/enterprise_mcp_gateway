// Mirrors backend/app/schemas/*.py. Keep in step with the API.

export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };
export type JsonObject = { [key: string]: Json };

export interface Page<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

export interface ErrorEnvelope {
  error: { code: string; message: string; request_id?: string | null; details?: Json };
}

// --- auth / users ---

export type RoleName = "admin" | "developer" | "viewer";

export type Permission =
  | "servers:read"
  | "servers:manage"
  | "servers:operate"
  | "tools:read"
  | "tools:execute"
  | "tools:manage"
  | "executions:read"
  | "executions:read_all"
  | "approvals:read"
  | "approvals:decide"
  | "users:read"
  | "users:manage"
  | "audit:read"
  | "metrics:read"
  | "agent:run";

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;
}

export interface User {
  id: string;
  email: string;
  full_name: string;
  role: string;
  is_active: boolean;
  permissions: string[];
  created_at: string;
}

export interface UserCreate {
  email: string;
  password: string;
  full_name?: string;
  role: RoleName;
}

export interface UserUpdate {
  role?: RoleName;
  is_active?: boolean;
  full_name?: string;
}

export interface Role {
  name: string;
  description: string;
  permissions: string[];
}

export type ServerAccess = "use" | "manage";
export type PermissionEffect = "allow" | "deny";

export interface ServerGrant {
  server_id: string;
  server_name: string;
  access_level: ServerAccess;
}

export interface ToolGrant {
  tool_id: string;
  tool_name: string;
  server_id: string;
  server_name: string;
  effect: PermissionEffect;
}

export interface UserGrants {
  servers: ServerGrant[];
  tools: ToolGrant[];
}

// --- MCP servers / tools ---

export type Transport = "stdio" | "streamable_http";
export type HealthStatus = "disconnected" | "connecting" | "connected" | "backoff" | "failed";

export interface McpServer {
  id: string;
  name: string;
  slug: string;
  description: string;
  transport: Transport;
  enabled: boolean;
  health_status: HealthStatus;
  last_error: string | null;
  last_connected_at: string | null;
  last_health_check_at: string | null;
  created_at: string;
  updated_at: string;
  tool_count: number;
  can_operate: boolean;
  /** Only present for users who can operate the server. */
  config: JsonObject | null;
  /** Names of stored secrets; values are never returned. */
  auth_config_keys: Record<string, string[]> | null;
}

export interface ServerCreate {
  name: string;
  description?: string;
  transport: Transport;
  config: JsonObject;
  auth_config?: JsonObject | null;
  enabled?: boolean;
}

export interface ServerUpdate {
  name?: string;
  description?: string;
  config?: JsonObject;
  auth_config?: JsonObject;
}

export interface ServerHealth {
  status: string;
  healthy: boolean;
  latency_ms: number | null;
  last_error: string | null;
  checked_at: string;
  attempts: number;
  server_name: string | null;
  server_version: string | null;
}

export interface SyncReport {
  tools_added: number;
  tools_changed: number;
  tools_removed: number;
  tools_total: number;
  resources_total: number;
  prompts_total: number;
  skipped: number;
}

export interface Tool {
  id: string;
  server_id: string;
  server_name: string;
  server_enabled: boolean;
  name: string;
  alias: string;
  title: string | null;
  description: string;
  input_schema: JsonObject;
  annotations: JsonObject;
  enabled: boolean;
  is_available: boolean;
  requires_approval: boolean;
  definition_changed_at: string | null;
  last_seen_at: string;
  can_execute: boolean;
  access_reason: string;
}

export interface ToolUpdate {
  enabled?: boolean;
  requires_approval?: boolean;
}

export interface ExecutionResult {
  execution_id: string;
  status: string;
  is_error: boolean;
  content: JsonObject[];
  structured_content: JsonObject | null;
  duration_ms: number;
  error: string | null;
  truncated: boolean;
}

export interface ToolExecuteResponse {
  outcome: "executed" | "approval_required";
  result: ExecutionResult | null;
  approval_request_id: string | null;
}

export interface Resource {
  id: string;
  server_id: string;
  server_name: string;
  uri: string;
  name: string;
  description: string;
  mime_type: string | null;
  is_template: boolean;
  is_available: boolean;
}

export interface PromptArgument {
  name: string;
  description?: string;
  required?: boolean;
}

export interface Prompt {
  id: string;
  server_id: string;
  server_name: string;
  name: string;
  description: string;
  arguments: PromptArgument[];
  is_available: boolean;
}

// --- activity ---

export type ExecutionStatus = "running" | "success" | "error" | "timeout" | "denied" | "invalid";

export interface Execution {
  id: string;
  user_id: string | null;
  user_email: string;
  server_id: string | null;
  server_name: string;
  tool_id: string | null;
  tool_name: string;
  source: string;
  arguments: JsonObject;
  status: ExecutionStatus;
  error: string | null;
  duration_ms: number | null;
  approval_request_id: string | null;
  request_id: string | null;
  started_at: string;
  finished_at: string | null;
}

export type ApprovalStatus =
  | "pending"
  | "approved"
  | "rejected"
  | "expired"
  | "executed"
  | "failed";

export interface Approval {
  id: string;
  requester_id: string;
  requester_email: string;
  tool_id: string | null;
  server_id: string | null;
  tool_name: string;
  server_name: string;
  arguments: JsonObject;
  source: string;
  status: ApprovalStatus;
  decided_by_email: string | null;
  decided_at: string | null;
  decision_comment: string | null;
  expires_at: string;
  execution_id: string | null;
  result: JsonObject | null;
  created_at: string;
  can_decide: boolean;
}

export interface AuditLog {
  id: string;
  actor_id: string | null;
  actor_email: string | null;
  action: string;
  resource_type: string | null;
  resource_id: string | null;
  outcome: string;
  details: JsonObject;
  request_id: string | null;
  created_at: string;
}

export interface PerServerMetrics {
  server_name: string;
  executions: number;
  failed: number;
  average_latency_ms: number | null;
  max_latency_ms: number | null;
}

export interface ActivityItem {
  id: string;
  action: string;
  actor_email: string | null;
  resource_type: string | null;
  resource_id: string | null;
  outcome: string;
  created_at: string;
}

export interface Metrics {
  total_servers: number;
  enabled_servers: number;
  active_connections: number;
  available_tools: number;
  total_executions: number;
  successful_executions: number;
  failed_executions: number;
  denied_executions: number;
  average_latency_ms: number | null;
  pending_approvals: number;
  llm_input_tokens: number;
  llm_output_tokens: number;
  llm_estimated_cost_usd: number;
  per_server: PerServerMetrics[];
  recent_activity: ActivityItem[];
}

export interface AgentRun {
  thread_id: string;
  status: string;
  output: string | null;
  pending_approval_ids: string[];
  messages: JsonObject[];
  error: string | null;
}
