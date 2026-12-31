import { useState } from "react";
import { Link } from "react-router-dom";

import {
  Button,
  Card,
  ErrorBanner,
  inputClass,
  JsonBlock,
  PageHeader,
  StatusBadge,
} from "../components/ui";
import { api, errorMessage } from "../services/api";
import type { AgentRun } from "../types/api";

export default function AgentPage() {
  const [message, setMessage] = useState("");
  const [run, setRun] = useState<AgentRun | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function call(action: () => Promise<AgentRun>) {
    setBusy(true);
    setError(null);
    try {
      setRun(await action());
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader
        title="Agent"
        subtitle="Ask the agent to work with the tools you are permitted to use. Sensitive calls pause for approval."
      />
      <Card>
        <div className="space-y-3 p-4">
          <textarea
            className={inputClass}
            rows={4}
            maxLength={8000}
            placeholder="What should the agent do?"
            value={message}
            onChange={(e) => setMessage(e.target.value)}
          />
          <Button
            variant="primary"
            disabled={busy || message.trim() === ""}
            onClick={() => void call(() => api.runAgent(message.trim()))}
          >
            {busy ? "Running…" : "Run"}
          </Button>
          {error && <ErrorBanner message={error} />}
        </div>
      </Card>
      {run && (
        <Card
          className="mt-6"
          title={
            <span className="flex items-center gap-2">
              Run <span className="font-mono text-xs text-slate-500">{run.thread_id}</span>
              <StatusBadge status={run.status} />
            </span>
          }
          actions={
            <Button small disabled={busy} onClick={() => void call(() => api.agentRun(run.thread_id))}>
              Check status
            </Button>
          }
        >
          <div className="space-y-4 p-4">
            {run.error && <ErrorBanner message={run.error} />}
            {run.pending_approval_ids.length > 0 && (
              <div className="rounded-md border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
                Paused: {run.pending_approval_ids.length} operation(s) are waiting in the{" "}
                <Link className="underline" to="/approvals">
                  Approval Center
                </Link>
                . Check status again after a decision.
              </div>
            )}
            {run.output && <p className="whitespace-pre-wrap text-sm text-slate-800">{run.output}</p>}
            <details>
              <summary className="cursor-pointer text-xs font-medium text-slate-500">
                Transcript ({run.messages.length} messages)
              </summary>
              <div className="mt-2">
                <JsonBlock value={run.messages} maxHeight="24rem" />
              </div>
            </details>
          </div>
        </Card>
      )}
    </>
  );
}
