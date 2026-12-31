import { Link } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import {
  Button,
  Card,
  Empty,
  ErrorBanner,
  PageHeader,
  Spinner,
  StatusBadge,
  tdClass,
  thClass,
} from "../components/ui";
import { formatDate, formatMs, formatPercent } from "../lib/format";
import { useQuery } from "../lib/hooks";
import { api } from "../services/api";

function Stat({ label, value, hint }: { label: string; value: string | number; hint?: string }) {
  return (
    <div className="rounded-lg border border-slate-200 bg-white p-4">
      <div className="text-xs font-medium uppercase tracking-wide text-slate-500">{label}</div>
      <div className="mt-1 text-2xl font-semibold text-slate-900">{value}</div>
      {hint && <div className="mt-1 text-xs text-slate-500">{hint}</div>}
    </div>
  );
}

export default function DashboardPage() {
  const { can } = useAuth();
  const metrics = useQuery((signal) => api.metrics(signal), []);
  const servers = useQuery(
    (signal) => (can("servers:read") ? api.servers(signal) : Promise.resolve([])),
    [],
  );
  const m = metrics.data;

  return (
    <>
      <PageHeader
        title="Dashboard"
        subtitle="Gateway activity at a glance"
        actions={
          <Button
            onClick={() => {
              metrics.reload();
              servers.reload();
            }}
          >
            Refresh
          </Button>
        }
      />
      {metrics.error && <ErrorBanner message={metrics.error} onRetry={metrics.reload} />}
      {!m && metrics.loading && <Spinner />}
      {m && (
        <div className="space-y-6">
          <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
            <Stat
              label="MCP servers"
              value={m.total_servers}
              hint={`${m.enabled_servers} enabled · ${m.active_connections} connected`}
            />
            <Stat label="Available tools" value={m.available_tools} />
            <Stat
              label="Executions"
              value={m.total_executions}
              hint={`${m.failed_executions} failed · ${m.denied_executions} denied`}
            />
            <Stat
              label="Success rate"
              value={formatPercent(m.successful_executions, m.total_executions)}
              hint={`${m.successful_executions} successful`}
            />
            <Stat label="Average latency" value={formatMs(m.average_latency_ms)} />
            <Stat label="Pending approvals" value={m.pending_approvals} />
            <Stat
              label="LLM tokens"
              value={(m.llm_input_tokens + m.llm_output_tokens).toLocaleString()}
              hint={`${m.llm_input_tokens.toLocaleString()} in · ${m.llm_output_tokens.toLocaleString()} out`}
            />
            <Stat label="Estimated LLM cost" value={`$${m.llm_estimated_cost_usd.toFixed(4)}`} />
          </div>

          <div className="grid gap-6 xl:grid-cols-2">
            <Card title="Server status" actions={<Link className="text-xs text-indigo-600 hover:underline" to="/servers">Manage</Link>}>
              {servers.error && <div className="p-4"><ErrorBanner message={servers.error} /></div>}
              {servers.data && servers.data.length === 0 && <Empty>No servers registered.</Empty>}
              {servers.data && servers.data.length > 0 && (
                <table className="w-full">
                  <thead>
                    <tr>
                      <th className={thClass}>Server</th>
                      <th className={thClass}>Status</th>
                      <th className={thClass}>Tools</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {servers.data.map((s) => (
                      <tr key={s.id}>
                        <td className={tdClass}>
                          <div className="font-medium text-slate-900">{s.name}</div>
                          {s.last_error && (
                            <div className="mt-0.5 break-words text-xs text-red-600">{s.last_error}</div>
                          )}
                        </td>
                        <td className={tdClass}>
                          {s.enabled ? <StatusBadge status={s.health_status} /> : <StatusBadge status="disabled" />}
                        </td>
                        <td className={tdClass}>{s.tool_count}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>

            <Card title="Executions by server">
              {m.per_server.length === 0 ? (
                <Empty>No executions yet.</Empty>
              ) : (
                <table className="w-full">
                  <thead>
                    <tr>
                      <th className={thClass}>Server</th>
                      <th className={thClass}>Executions</th>
                      <th className={thClass}>Failed</th>
                      <th className={thClass}>Avg</th>
                      <th className={thClass}>Max</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {m.per_server.map((row) => (
                      <tr key={row.server_name}>
                        <td className={`${tdClass} font-medium text-slate-900`}>{row.server_name}</td>
                        <td className={tdClass}>{row.executions}</td>
                        <td className={tdClass}>{row.failed}</td>
                        <td className={tdClass}>{formatMs(row.average_latency_ms)}</td>
                        <td className={tdClass}>{formatMs(row.max_latency_ms)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>
          </div>

          <Card title="Recent activity">
            {m.recent_activity.length === 0 ? (
              <Empty>No recent activity.</Empty>
            ) : (
              <table className="w-full">
                <thead>
                  <tr>
                    <th className={thClass}>When</th>
                    <th className={thClass}>Action</th>
                    <th className={thClass}>Actor</th>
                    <th className={thClass}>Outcome</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {m.recent_activity.map((item) => (
                    <tr key={item.id}>
                      <td className={`${tdClass} whitespace-nowrap`}>{formatDate(item.created_at)}</td>
                      <td className={`${tdClass} font-mono text-xs`}>{item.action}</td>
                      <td className={tdClass}>{item.actor_email ?? "system"}</td>
                      <td className={tdClass}>
                        <StatusBadge status={item.outcome} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
        </div>
      )}
    </>
  );
}
