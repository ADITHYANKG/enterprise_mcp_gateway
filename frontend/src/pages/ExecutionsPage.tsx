import { useState } from "react";

import { useAuth } from "../auth/AuthContext";
import {
  Button,
  Card,
  DescriptionList,
  Drawer,
  Empty,
  ErrorBanner,
  inputClass,
  JsonBlock,
  PageHeader,
  Pagination,
  Spinner,
  StatusBadge,
  tdClass,
  thClass,
} from "../components/ui";
import { formatDate, formatMs } from "../lib/format";
import { useQuery } from "../lib/hooks";
import { api } from "../services/api";
import type { Execution, ExecutionStatus } from "../types/api";

const PAGE_SIZE = 25;
const STATUSES: ExecutionStatus[] = ["success", "error", "timeout", "denied", "invalid", "running"];

export default function ExecutionsPage() {
  const { can } = useAuth();
  const [status, setStatus] = useState("");
  const [serverId, setServerId] = useState("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<Execution | null>(null);
  const servers = useQuery(
    (signal) => (can("servers:read") ? api.servers(signal) : Promise.resolve([])),
    [],
  );
  const executions = useQuery(
    (signal) =>
      api.executions(
        { status: status || undefined, server_id: serverId || undefined, limit: PAGE_SIZE, offset },
        signal,
      ),
    [status, serverId, offset],
  );

  return (
    <>
      <PageHeader
        title="Execution Logs"
        subtitle={
          can("executions:read_all")
            ? "Every tool call attempted through the gateway"
            : "Tool calls you have attempted"
        }
      />
      <Card>
        <div className="flex flex-wrap gap-3 border-b border-slate-200 p-4">
          <select
            className={`${inputClass} max-w-44`}
            aria-label="Status"
            value={status}
            onChange={(e) => {
              setStatus(e.target.value);
              setOffset(0);
            }}
          >
            <option value="">All statuses</option>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
          <select
            className={`${inputClass} max-w-56`}
            aria-label="Server"
            value={serverId}
            onChange={(e) => {
              setServerId(e.target.value);
              setOffset(0);
            }}
          >
            <option value="">All servers</option>
            {servers.data?.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </select>
          <Button onClick={executions.reload}>Reload</Button>
        </div>
        {executions.error && (
          <div className="p-4">
            <ErrorBanner message={executions.error} onRetry={executions.reload} />
          </div>
        )}
        {!executions.data && executions.loading && <Spinner />}
        {executions.data && executions.data.items.length === 0 && <Empty>No executions found.</Empty>}
        {executions.data && executions.data.items.length > 0 && (
          <table className="w-full">
            <thead>
              <tr>
                <th className={thClass}>Started</th>
                <th className={thClass}>Tool</th>
                <th className={thClass}>User</th>
                <th className={thClass}>Source</th>
                <th className={thClass}>Status</th>
                <th className={thClass}>Duration</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {executions.data.items.map((e) => (
                <tr key={e.id} className="cursor-pointer hover:bg-slate-50" onClick={() => setSelected(e)}>
                  <td className={`${tdClass} whitespace-nowrap`}>{formatDate(e.started_at)}</td>
                  <td className={tdClass}>
                    <span className="font-medium text-slate-900">{e.tool_name}</span>
                    <span className="text-slate-400"> · {e.server_name}</span>
                  </td>
                  <td className={tdClass}>{e.user_email}</td>
                  <td className={tdClass}>{e.source}</td>
                  <td className={tdClass}>
                    <StatusBadge status={e.status} />
                  </td>
                  <td className={`${tdClass} whitespace-nowrap`}>{formatMs(e.duration_ms)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {executions.data && (
          <Pagination total={executions.data.total} limit={PAGE_SIZE} offset={offset} onChange={setOffset} />
        )}
      </Card>
      {selected && (
        <Drawer title={`${selected.server_name} / ${selected.tool_name}`} onClose={() => setSelected(null)}>
          <DescriptionList
            items={[
              ["Status", <StatusBadge key="s" status={selected.status} />],
              ["User", selected.user_email],
              ["Source", selected.source],
              ["Started", formatDate(selected.started_at)],
              ["Finished", formatDate(selected.finished_at)],
              ["Duration", formatMs(selected.duration_ms)],
              ["Execution ID", <span key="i" className="font-mono text-xs">{selected.id}</span>],
              ["Request ID", <span key="r" className="font-mono text-xs">{selected.request_id ?? "—"}</span>],
              [
                "Approval",
                <span key="a" className="font-mono text-xs">{selected.approval_request_id ?? "—"}</span>,
              ],
            ]}
          />
          {selected.error && (
            <div>
              <h3 className="mb-2 text-sm font-semibold text-slate-800">Error</h3>
              <ErrorBanner message={selected.error} />
            </div>
          )}
          <div>
            <h3 className="mb-2 text-sm font-semibold text-slate-800">Arguments (secrets redacted)</h3>
            <JsonBlock value={selected.arguments} />
          </div>
          <p className="text-xs text-slate-500">
            Tool output is returned to the caller and is not stored in the execution log.
          </p>
        </Drawer>
      )}
    </>
  );
}
