import { useState } from "react";

import {
  Button,
  Card,
  DescriptionList,
  Drawer,
  Empty,
  ErrorBanner,
  Input,
  inputClass,
  JsonBlock,
  PageHeader,
  Pagination,
  Spinner,
  StatusBadge,
  tdClass,
  thClass,
} from "../components/ui";
import { formatDate } from "../lib/format";
import { useDebounced, useQuery } from "../lib/hooks";
import { api } from "../services/api";
import type { AuditLog } from "../types/api";

const PAGE_SIZE = 50;

export default function AuditPage() {
  const [action, setAction] = useState("");
  const [outcome, setOutcome] = useState("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<AuditLog | null>(null);
  const debouncedAction = useDebounced(action);
  const logs = useQuery(
    (signal) =>
      api.auditLogs(
        {
          action: debouncedAction.trim() || undefined,
          outcome: outcome || undefined,
          limit: PAGE_SIZE,
          offset,
        },
        signal,
      ),
    [debouncedAction, outcome, offset],
  );

  return (
    <>
      <PageHeader title="Audit Log" subtitle="Security-relevant events, newest first" />
      <Card>
        <div className="flex flex-wrap gap-3 border-b border-slate-200 p-4">
          <Input
            className="max-w-xs font-mono"
            placeholder="Exact action, e.g. tool.executed"
            maxLength={64}
            value={action}
            onChange={(e) => {
              setAction(e.target.value);
              setOffset(0);
            }}
          />
          <select
            className={`${inputClass} max-w-44`}
            aria-label="Outcome"
            value={outcome}
            onChange={(e) => {
              setOutcome(e.target.value);
              setOffset(0);
            }}
          >
            <option value="">All outcomes</option>
            <option value="success">success</option>
            <option value="failure">failure</option>
            <option value="denied">denied</option>
          </select>
          <Button onClick={logs.reload}>Reload</Button>
        </div>
        {logs.error && (
          <div className="p-4">
            <ErrorBanner message={logs.error} onRetry={logs.reload} />
          </div>
        )}
        {!logs.data && logs.loading && <Spinner />}
        {logs.data && logs.data.items.length === 0 && <Empty>No audit events match.</Empty>}
        {logs.data && logs.data.items.length > 0 && (
          <table className="w-full">
            <thead>
              <tr>
                <th className={thClass}>When</th>
                <th className={thClass}>Action</th>
                <th className={thClass}>Actor</th>
                <th className={thClass}>Resource</th>
                <th className={thClass}>Outcome</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {logs.data.items.map((log) => (
                <tr key={log.id} className="cursor-pointer hover:bg-slate-50" onClick={() => setSelected(log)}>
                  <td className={`${tdClass} whitespace-nowrap`}>{formatDate(log.created_at)}</td>
                  <td className={`${tdClass} font-mono text-xs`}>{log.action}</td>
                  <td className={tdClass}>{log.actor_email ?? "system"}</td>
                  <td className={tdClass}>{log.resource_type ?? "—"}</td>
                  <td className={tdClass}>
                    <StatusBadge status={log.outcome} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {logs.data && (
          <Pagination total={logs.data.total} limit={PAGE_SIZE} offset={offset} onChange={setOffset} />
        )}
      </Card>
      {selected && (
        <Drawer title={selected.action} onClose={() => setSelected(null)}>
          <DescriptionList
            items={[
              ["When", formatDate(selected.created_at)],
              ["Actor", selected.actor_email ?? "system"],
              ["Outcome", <StatusBadge key="o" status={selected.outcome} />],
              ["Resource", `${selected.resource_type ?? "—"} ${selected.resource_id ?? ""}`],
              ["Request ID", <span key="r" className="font-mono text-xs">{selected.request_id ?? "—"}</span>],
            ]}
          />
          <JsonBlock value={selected.details} />
        </Drawer>
      )}
    </>
  );
}
