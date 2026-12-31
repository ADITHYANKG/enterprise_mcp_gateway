import { useState } from "react";

import { useAuth } from "../auth/AuthContext";
import {
  Button,
  Card,
  DescriptionList,
  Empty,
  ErrorBanner,
  Input,
  inputClass,
  JsonBlock,
  PageHeader,
  Pagination,
  Spinner,
  StatusBadge,
  useToast,
} from "../components/ui";
import { formatDate } from "../lib/format";
import { useQuery } from "../lib/hooks";
import { api, errorMessage } from "../services/api";
import type { Approval, ApprovalStatus } from "../types/api";

const PAGE_SIZE = 20;
const STATUSES: ApprovalStatus[] = ["pending", "executed", "failed", "rejected", "expired", "approved"];

function ApprovalCard({
  approval: initial,
  isApprover,
  onDecided,
}: {
  approval: Approval;
  isApprover: boolean;
  onDecided: () => void;
}) {
  const toast = useToast();
  const [approval, setApproval] = useState(initial);
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function decide(action: "approve" | "reject") {
    setBusy(action);
    setError(null);
    try {
      const updated = await api.decideApproval(approval.id, action, comment.trim());
      setApproval(updated);
      toast.success(
        action === "reject"
          ? "Request rejected"
          : updated.status === "executed"
            ? "Approved and executed"
            : `Approved; execution ${updated.status}`,
      );
      onDecided();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(null);
    }
  }

  const pending = approval.status === "pending";
  return (
    <Card
      title={
        <span className="flex flex-wrap items-center gap-2">
          {approval.server_name} / {approval.tool_name}
          <StatusBadge status={approval.status} />
        </span>
      }
    >
      <div className="space-y-4 p-4">
        <DescriptionList
          items={[
            ["Requested by", approval.requester_email],
            ["Requested", formatDate(approval.created_at)],
            ["Source", approval.source],
            ["Expires", formatDate(approval.expires_at)],
            ...(approval.decided_by_email
              ? ([
                  ["Decided by", approval.decided_by_email],
                  ["Decided", formatDate(approval.decided_at)],
                  ["Comment", approval.decision_comment ?? "—"],
                ] as [string, string][])
              : []),
          ]}
        />
        <div>
          <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">
            Exact arguments that will run
          </h3>
          <JsonBlock value={approval.arguments} maxHeight="14rem" />
        </div>
        {approval.result && (
          <div>
            <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">
              Execution result
            </h3>
            <JsonBlock value={approval.result} maxHeight="14rem" />
          </div>
        )}
        {error && <ErrorBanner message={error} />}
        {pending && isApprover && (
          <div className="space-y-2 border-t border-slate-200 pt-4">
            <div className="flex flex-wrap items-center gap-2">
              <Input
                className="max-w-md"
                placeholder="Comment (optional)"
                maxLength={1000}
                disabled={!approval.can_decide}
                value={comment}
                onChange={(e) => setComment(e.target.value)}
              />
              <Button
                variant="primary"
                disabled={!approval.can_decide || busy !== null}
                onClick={() => void decide("approve")}
              >
                {busy === "approve" ? "Approving…" : "Approve & execute"}
              </Button>
              <Button
                variant="danger"
                disabled={!approval.can_decide || busy !== null}
                onClick={() => void decide("reject")}
              >
                {busy === "reject" ? "Rejecting…" : "Reject"}
              </Button>
            </div>
            {!approval.can_decide && (
              <p className="text-xs text-slate-500">
                You cannot decide this request (requests you raised yourself need a different approver).
              </p>
            )}
          </div>
        )}
        {pending && !isApprover && (
          <p className="border-t border-slate-200 pt-3 text-xs text-slate-500">
            Waiting for an approver. Nothing has been executed.
          </p>
        )}
      </div>
    </Card>
  );
}

export default function ApprovalsPage() {
  const { can } = useAuth();
  const [status, setStatus] = useState<string>("pending");
  const [offset, setOffset] = useState(0);
  const approvals = useQuery(
    (signal) => api.approvals({ status: status || undefined, limit: PAGE_SIZE, offset }, signal),
    [status, offset],
  );
  const isApprover = can("approvals:decide");

  return (
    <>
      <PageHeader
        title="Approval Center"
        subtitle={
          isApprover
            ? "Sensitive operations waiting for a human decision"
            : "Approval requests you have raised"
        }
        actions={
          <>
            <select
              className={`${inputClass} w-44`}
              aria-label="Status"
              value={status}
              onChange={(e) => {
                setStatus(e.target.value);
                setOffset(0);
              }}
            >
              <option value="">All (history)</option>
              {STATUSES.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
            <Button onClick={approvals.reload}>Reload</Button>
          </>
        }
      />
      {approvals.error && <ErrorBanner message={approvals.error} onRetry={approvals.reload} />}
      {!approvals.data && approvals.loading && <Spinner />}
      {approvals.data && approvals.data.items.length === 0 && (
        <Card>
          <Empty>{status === "pending" ? "Nothing is waiting for approval." : "No requests found."}</Empty>
        </Card>
      )}
      <div className="space-y-4">
        {approvals.data?.items.map((approval) => (
          <ApprovalCard
            // Remount when the server's view of the request changes.
            key={`${approval.id}:${approval.status}`}
            approval={approval}
            isApprover={isApprover}
            // The decided card keeps showing its result; the list is not reloaded underneath it.
            onDecided={() => undefined}
          />
        ))}
      </div>
      {approvals.data && approvals.data.total > PAGE_SIZE && (
        <Card className="mt-4">
          <Pagination total={approvals.data.total} limit={PAGE_SIZE} offset={offset} onChange={setOffset} />
        </Card>
      )}
    </>
  );
}
