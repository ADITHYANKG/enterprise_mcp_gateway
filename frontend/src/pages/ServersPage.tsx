import { useState } from "react";
import type { FormEvent } from "react";

import { useAuth } from "../auth/AuthContext";
import {
  Badge,
  Button,
  Card,
  ConfirmDialog,
  DescriptionList,
  Empty,
  ErrorBanner,
  Field,
  Input,
  inputClass,
  JsonBlock,
  Modal,
  PageHeader,
  Spinner,
  StatusBadge,
  useToast,
} from "../components/ui";
import { formatDate, formatMs, parseKeyValueLines } from "../lib/format";
import { useQuery } from "../lib/hooks";
import { api, errorMessage } from "../services/api";
import type { JsonObject, McpServer, ServerHealth, Transport } from "../types/api";

function ServerForm({
  server,
  onClose,
  onSaved,
}: {
  server: McpServer | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useToast();
  const editing = server !== null;
  const config = server?.config ?? {};
  const [name, setName] = useState(server?.name ?? "");
  const [description, setDescription] = useState(server?.description ?? "");
  const [transport, setTransport] = useState<Transport>(server?.transport ?? "stdio");
  const [command, setCommand] = useState(typeof config.command === "string" ? config.command : "");
  const [args, setArgs] = useState(
    Array.isArray(config.args) ? config.args.map((a) => String(a)).join("\n") : "",
  );
  const [cwd, setCwd] = useState(typeof config.cwd === "string" ? config.cwd : "");
  const [url, setUrl] = useState(typeof config.url === "string" ? config.url : "");
  const [secrets, setSecrets] = useState("");
  const [clearSecrets, setClearSecrets] = useState(false);
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const secretKind = transport === "stdio" ? "env" : "headers";
  const storedKeys = server?.auth_config_keys?.[secretKind] ?? [];

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    const parsed = parseKeyValueLines(secrets);
    if (parsed.error) {
      setError(parsed.error);
      return;
    }
    const newConfig: JsonObject =
      transport === "stdio"
        ? {
            command: command.trim(),
            args: args
              .split("\n")
              .map((a) => a.trim())
              .filter((a) => a !== ""),
            ...(cwd.trim() ? { cwd: cwd.trim() } : {}),
          }
        : { url: url.trim() };
    const hasSecrets = Object.keys(parsed.values).length > 0;
    setBusy(true);
    try {
      if (editing) {
        await api.updateServer(server.id, {
          name,
          description,
          config: newConfig,
          // Omitted → stored secrets are kept; {} → cleared.
          ...(clearSecrets
            ? { auth_config: {} }
            : hasSecrets
              ? { auth_config: { [secretKind]: parsed.values } }
              : {}),
        });
        toast.success(`Updated ${name}`);
      } else {
        await api.createServer({
          name,
          description,
          transport,
          config: newConfig,
          auth_config: hasSecrets ? { [secretKind]: parsed.values } : null,
          enabled,
        });
        toast.success(`Registered ${name}`);
      }
      onSaved();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title={editing ? `Edit ${server.name}` : "Register MCP server"} onClose={onClose} wide>
      <form onSubmit={(e) => void submit(e)} className="space-y-4">
        {error && <ErrorBanner message={error} />}
        <div className="grid grid-cols-2 gap-4">
          <Field label="Name">
            <Input required maxLength={100} value={name} onChange={(e) => setName(e.target.value)} />
          </Field>
          <Field label="Transport" hint={editing ? "Cannot be changed after registration" : undefined}>
            <select
              className={inputClass}
              disabled={editing}
              value={transport}
              onChange={(e) => setTransport(e.target.value as Transport)}
            >
              <option value="stdio">stdio (local process)</option>
              <option value="streamable_http">Streamable HTTP (remote)</option>
            </select>
          </Field>
        </div>
        <Field label="Description">
          <Input maxLength={2000} value={description} onChange={(e) => setDescription(e.target.value)} />
        </Field>
        {transport === "stdio" ? (
          <>
            <Field label="Command" hint="Must be on the gateway's command allowlist">
              <Input required value={command} onChange={(e) => setCommand(e.target.value)} placeholder="npx" />
            </Field>
            <Field label="Arguments" hint="One per line">
              <textarea
                className={`${inputClass} font-mono`}
                rows={3}
                value={args}
                onChange={(e) => setArgs(e.target.value)}
              />
            </Field>
            <Field label="Working directory (optional)">
              <Input value={cwd} onChange={(e) => setCwd(e.target.value)} />
            </Field>
          </>
        ) : (
          <Field label="URL" hint="Private and loopback addresses are rejected by the gateway">
            <Input
              required
              type="url"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://mcp.example.com/mcp"
            />
          </Field>
        )}
        <Field
          label={transport === "stdio" ? "Secret environment variables" : "Secret headers"}
          hint={
            editing
              ? `KEY=value, one per line. Leave empty to keep stored secrets${
                  storedKeys.length ? ` (${storedKeys.join(", ")})` : ""
                }. Entering any replaces all of them.`
              : "KEY=value, one per line. Stored encrypted; never shown again."
          }
        >
          <textarea
            className={`${inputClass} font-mono`}
            rows={3}
            autoComplete="off"
            spellCheck={false}
            disabled={clearSecrets}
            value={secrets}
            onChange={(e) => setSecrets(e.target.value)}
          />
        </Field>
        {editing && storedKeys.length > 0 && (
          <label className="flex items-center gap-2 text-sm text-slate-700">
            <input type="checkbox" checked={clearSecrets} onChange={(e) => setClearSecrets(e.target.checked)} />
            Clear stored secrets
          </label>
        )}
        {!editing && (
          <label className="flex items-center gap-2 text-sm text-slate-700">
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
            Enabled
          </label>
        )}
        <div className="flex justify-end gap-2 pt-2">
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" disabled={busy}>
            {busy ? "Saving…" : editing ? "Save changes" : "Register"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

function ServerCard({
  server,
  canManage,
  onChanged,
  onEdit,
  onDelete,
}: {
  server: McpServer;
  canManage: boolean;
  onChanged: () => void;
  onEdit: () => void;
  onDelete: () => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const [health, setHealth] = useState<ServerHealth | null>(null);

  async function run(label: string, action: () => Promise<string>) {
    setBusy(label);
    try {
      toast.success(await action());
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      onChanged();
    }
  }

  const act = (action: "enable" | "disable" | "connect" | "disconnect") =>
    run(action, async () => {
      const updated = await api.serverAction(server.id, action);
      if (action === "connect" && updated.health_status !== "connected") {
        throw new Error(updated.last_error ?? `Server is ${updated.health_status}`);
      }
      return `${server.name}: ${action} done`;
    });

  const connected = server.health_status === "connected";
  const active = connected || server.health_status === "connecting" || server.health_status === "backoff";

  return (
    <Card
      title={
        <span className="flex flex-wrap items-center gap-2">
          {server.name}
          {server.enabled ? <StatusBadge status={server.health_status} /> : <Badge>disabled</Badge>}
          <Badge tone="blue">{server.transport === "stdio" ? "stdio" : "HTTP"}</Badge>
        </span>
      }
      actions={
        <>
          <Button
            small
            disabled={busy !== null}
            onClick={() =>
              void run("health", async () => {
                const report = await api.serverHealth(server.id);
                setHealth(report);
                return `${server.name}: ${report.healthy ? "healthy" : "unhealthy"}`;
              })
            }
          >
            {busy === "health" ? "Checking…" : "Health check"}
          </Button>
          {server.can_operate && (
            <>
              {server.enabled && !active && (
                <Button small variant="primary" disabled={busy !== null} onClick={() => void act("connect")}>
                  {busy === "connect" ? "Connecting…" : "Connect"}
                </Button>
              )}
              {active && (
                <Button small disabled={busy !== null} onClick={() => void act("disconnect")}>
                  Disconnect
                </Button>
              )}
              {connected && (
                <Button
                  small
                  disabled={busy !== null}
                  onClick={() =>
                    void run("refresh", async () => {
                      const r = await api.refreshServer(server.id);
                      return `${server.name}: ${r.tools_total} tools (+${r.tools_added}, ~${r.tools_changed}, −${r.tools_removed}), ${r.resources_total} resources, ${r.prompts_total} prompts`;
                    })
                  }
                >
                  {busy === "refresh" ? "Refreshing…" : "Refresh discovery"}
                </Button>
              )}
              <Button small disabled={busy !== null} onClick={() => void act(server.enabled ? "disable" : "enable")}>
                {server.enabled ? "Disable" : "Enable"}
              </Button>
            </>
          )}
          {canManage && (
            <>
              <Button small onClick={onEdit}>
                Edit
              </Button>
              <Button small variant="danger" onClick={onDelete}>
                Delete
              </Button>
            </>
          )}
        </>
      }
    >
      <div className="space-y-3 p-4">
        {server.description && <p className="text-sm text-slate-600">{server.description}</p>}
        {server.last_error && <ErrorBanner message={server.last_error} />}
        <DescriptionList
          items={[
            ["Tools", server.tool_count],
            ["Last connected", formatDate(server.last_connected_at)],
            ["Last health check", formatDate(server.last_health_check_at)],
            ...(server.auth_config_keys
              ? ([
                  [
                    "Stored secrets",
                    Object.values(server.auth_config_keys).flat().join(", ") || "none",
                  ],
                ] as [string, string][])
              : []),
          ]}
        />
        {server.config && <JsonBlock value={server.config} maxHeight="8rem" />}
        {health && (
          <div className="rounded-md border border-slate-200 bg-slate-50 p-3">
            <DescriptionList
              items={[
                ["Health", <StatusBadge key="h" status={health.healthy ? "success" : "failed"} />],
                ["State", health.status],
                ["Latency", formatMs(health.latency_ms)],
                ["Reported as", [health.server_name, health.server_version].filter(Boolean).join(" ") || "—"],
                ["Attempts", health.attempts],
                ["Checked", formatDate(health.checked_at)],
                ...(health.last_error ? ([["Error", health.last_error]] as [string, string][]) : []),
              ]}
            />
          </div>
        )}
      </div>
    </Card>
  );
}

export default function ServersPage() {
  const { can } = useAuth();
  const toast = useToast();
  const servers = useQuery((signal) => api.servers(signal), []);
  const [form, setForm] = useState<{ server: McpServer | null } | null>(null);
  const [deleting, setDeleting] = useState<McpServer | null>(null);
  const canManage = can("servers:manage");

  return (
    <>
      <PageHeader
        title="MCP Servers"
        subtitle="Registered servers, their connection state and discovery"
        actions={
          <>
            <Button onClick={servers.reload}>Reload</Button>
            {canManage && (
              <Button variant="primary" onClick={() => setForm({ server: null })}>
                Register server
              </Button>
            )}
          </>
        }
      />
      {servers.error && <ErrorBanner message={servers.error} onRetry={servers.reload} />}
      {!servers.data && servers.loading && <Spinner />}
      {servers.data && servers.data.length === 0 && (
        <Card>
          <Empty>No MCP servers registered yet.</Empty>
        </Card>
      )}
      <div className="space-y-4">
        {servers.data?.map((server) => (
          <ServerCard
            key={server.id}
            server={server}
            canManage={canManage}
            onChanged={servers.reload}
            onEdit={() => setForm({ server })}
            onDelete={() => setDeleting(server)}
          />
        ))}
      </div>
      {form && (
        <ServerForm
          server={form.server}
          onClose={() => setForm(null)}
          onSaved={() => {
            setForm(null);
            servers.reload();
          }}
        />
      )}
      {deleting && (
        <ConfirmDialog
          title="Delete server"
          message={`Delete "${deleting.name}"? It will be disconnected and its tools, grants and stored secrets removed. Execution history is kept.`}
          confirmLabel="Delete"
          onClose={() => setDeleting(null)}
          onConfirm={async () => {
            try {
              await api.deleteServer(deleting.id);
              toast.success(`Deleted ${deleting.name}`);
            } catch (e) {
              toast.error(errorMessage(e));
            }
            setDeleting(null);
            servers.reload();
          }}
        />
      )}
    </>
  );
}
