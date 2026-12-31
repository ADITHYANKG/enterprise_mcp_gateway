import { useState } from "react";
import type { FormEvent } from "react";

import { useAuth } from "../auth/AuthContext";
import {
  Badge,
  Button,
  Card,
  Drawer,
  Empty,
  ErrorBanner,
  Field,
  Input,
  inputClass,
  Modal,
  PageHeader,
  Pagination,
  Spinner,
  StatusBadge,
  tdClass,
  thClass,
  useToast,
} from "../components/ui";
import { formatDate } from "../lib/format";
import { useQuery } from "../lib/hooks";
import { api, errorMessage } from "../services/api";
import type { PermissionEffect, RoleName, ServerAccess, User } from "../types/api";

const PAGE_SIZE = 25;
const ROLES: RoleName[] = ["admin", "developer", "viewer"];

function CreateUserModal({ onClose, onCreated }: { onClose: () => void; onCreated: () => void }) {
  const toast = useToast();
  const [email, setEmail] = useState("");
  const [fullName, setFullName] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<RoleName>("viewer");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.createUser({ email, password, full_name: fullName, role });
      toast.success(`Created ${email}`);
      onCreated();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title="Create user" onClose={onClose}>
      <form onSubmit={(e) => void submit(e)} className="space-y-4">
        {error && <ErrorBanner message={error} />}
        <Field label="Email">
          <Input type="email" required autoComplete="off" value={email} onChange={(e) => setEmail(e.target.value)} />
        </Field>
        <Field label="Full name">
          <Input maxLength={200} value={fullName} onChange={(e) => setFullName(e.target.value)} />
        </Field>
        <Field label="Initial password" hint="At least 12 characters">
          <Input
            type="password"
            required
            minLength={12}
            maxLength={128}
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </Field>
        <Field label="Role">
          <select className={inputClass} value={role} onChange={(e) => setRole(e.target.value as RoleName)}>
            {ROLES.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </Field>
        <div className="flex justify-end gap-2">
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" disabled={busy}>
            {busy ? "Creating…" : "Create user"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

function GrantsDrawer({ user, canManage, onClose }: { user: User; canManage: boolean; onClose: () => void }) {
  const toast = useToast();
  const grants = useQuery(() => api.userGrants(user.id), [user.id]);
  const servers = useQuery((signal) => api.servers(signal), []);
  const [serverId, setServerId] = useState("");
  const [access, setAccess] = useState<ServerAccess>("use");
  const [toolServerId, setToolServerId] = useState("");
  const [toolId, setToolId] = useState("");
  const [effect, setEffect] = useState<PermissionEffect>("allow");
  const tools = useQuery(
    (signal) =>
      toolServerId
        ? api.tools({ server_id: toolServerId, limit: 200 }, signal)
        : Promise.resolve(null),
    [toolServerId],
  );

  async function run(action: () => Promise<void>, message: string) {
    try {
      await action();
      toast.success(message);
    } catch (e) {
      toast.error(errorMessage(e));
    }
    grants.reload();
  }

  return (
    <Drawer title={`Access for ${user.email}`} onClose={onClose}>
      <p className="text-sm text-slate-600">
        Role <Badge tone="blue">{user.role}</Badge>.{" "}
        {user.role === "admin"
          ? "Admins can use every server and tool unless a tool is explicitly denied."
          : user.role === "viewer"
            ? "Viewers cannot execute tools regardless of grants."
            : "Developers need a server grant and an allow on each tool they execute."}
      </p>
      {grants.error && <ErrorBanner message={grants.error} onRetry={grants.reload} />}
      {servers.error && <ErrorBanner message={servers.error} />}
      {!grants.data && grants.loading && <Spinner />}
      {grants.data && (
        <>
          <section>
            <h3 className="mb-2 text-sm font-semibold text-slate-800">Server grants</h3>
            {grants.data.servers.length === 0 ? (
              <p className="text-sm text-slate-500">No server grants.</p>
            ) : (
              <ul className="divide-y divide-slate-100 rounded-md border border-slate-200">
                {grants.data.servers.map((g) => (
                  <li key={g.server_id} className="flex items-center justify-between px-3 py-2 text-sm">
                    <span>
                      {g.server_name} <Badge tone={g.access_level === "manage" ? "amber" : "green"}>{g.access_level}</Badge>
                    </span>
                    {canManage && (
                      <Button
                        small
                        variant="ghost"
                        onClick={() =>
                          void run(() => api.removeServerGrant(user.id, g.server_id), "Server grant removed")
                        }
                      >
                        Remove
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
            )}
            {canManage && (
              <div className="mt-3 flex flex-wrap gap-2">
                <select className={`${inputClass} max-w-52`} aria-label="Server" value={serverId} onChange={(e) => setServerId(e.target.value)}>
                  <option value="">Select server…</option>
                  {servers.data?.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.name}
                    </option>
                  ))}
                </select>
                <select className={`${inputClass} max-w-48`} aria-label="Access level" value={access} onChange={(e) => setAccess(e.target.value as ServerAccess)}>
                  <option value="use">use (may be granted tools)</option>
                  <option value="manage">manage (also operate)</option>
                </select>
                <Button
                  small
                  variant="primary"
                  disabled={!serverId}
                  onClick={() => void run(() => api.setServerGrant(user.id, serverId, access), "Server grant saved")}
                >
                  Grant
                </Button>
              </div>
            )}
          </section>

          <section>
            <h3 className="mb-2 text-sm font-semibold text-slate-800">Tool permissions</h3>
            {grants.data.tools.length === 0 ? (
              <p className="text-sm text-slate-500">No tool permissions.</p>
            ) : (
              <ul className="divide-y divide-slate-100 rounded-md border border-slate-200">
                {grants.data.tools.map((g) => (
                  <li key={g.tool_id} className="flex items-center justify-between px-3 py-2 text-sm">
                    <span>
                      {g.server_name} / <span className="font-medium">{g.tool_name}</span>{" "}
                      <StatusBadge status={g.effect} />
                    </span>
                    {canManage && (
                      <Button
                        small
                        variant="ghost"
                        onClick={() =>
                          void run(() => api.removeToolGrant(user.id, g.tool_id), "Tool permission removed")
                        }
                      >
                        Remove
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
            )}
            {canManage && (
              <div className="mt-3 flex flex-wrap gap-2">
                <select
                  className={`${inputClass} max-w-44`}
                  aria-label="Tool server"
                  value={toolServerId}
                  onChange={(e) => {
                    setToolServerId(e.target.value);
                    setToolId("");
                  }}
                >
                  <option value="">Select server…</option>
                  {servers.data?.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.name}
                    </option>
                  ))}
                </select>
                <select className={`${inputClass} max-w-52`} aria-label="Tool" value={toolId} disabled={!tools.data} onChange={(e) => setToolId(e.target.value)}>
                  <option value="">Select tool…</option>
                  {tools.data?.items.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name}
                    </option>
                  ))}
                </select>
                <select className={`${inputClass} max-w-28`} aria-label="Effect" value={effect} onChange={(e) => setEffect(e.target.value as PermissionEffect)}>
                  <option value="allow">allow</option>
                  <option value="deny">deny</option>
                </select>
                <Button
                  small
                  variant="primary"
                  disabled={!toolId}
                  onClick={() => void run(() => api.setToolGrant(user.id, toolId, effect), "Tool permission saved")}
                >
                  Save
                </Button>
              </div>
            )}
            {tools.data && tools.data.total > tools.data.items.length && (
              <p className="mt-1 text-xs text-slate-500">
                Showing the first {tools.data.items.length} of {tools.data.total} tools on this server.
              </p>
            )}
            <p className="mt-2 text-xs text-slate-500">
              A deny overrides every grant, including the admin role. An allow only takes effect together
              with a grant on the tool's server.
            </p>
          </section>
        </>
      )}
    </Drawer>
  );
}

export default function UsersPage() {
  const { user: me, can } = useAuth();
  const toast = useToast();
  const [offset, setOffset] = useState(0);
  const [creating, setCreating] = useState(false);
  const [grantsFor, setGrantsFor] = useState<User | null>(null);
  const users = useQuery(() => api.users({ limit: PAGE_SIZE, offset }), [offset]);
  const roles = useQuery(() => api.roles(), []);
  const canManage = can("users:manage");

  async function update(user: User, body: { role?: RoleName; is_active?: boolean }, message: string) {
    try {
      await api.updateUser(user.id, body);
      toast.success(message);
    } catch (e) {
      toast.error(errorMessage(e));
    }
    users.reload();
  }

  return (
    <>
      <PageHeader
        title="User Management"
        subtitle="Accounts, roles and per-user access to servers and tools"
        actions={
          canManage && (
            <Button variant="primary" onClick={() => setCreating(true)}>
              Create user
            </Button>
          )
        }
      />
      <Card>
        {users.error && (
          <div className="p-4">
            <ErrorBanner message={users.error} onRetry={users.reload} />
          </div>
        )}
        {!users.data && users.loading && <Spinner />}
        {users.data && users.data.items.length === 0 && <Empty>No users.</Empty>}
        {users.data && users.data.items.length > 0 && (
          <table className="w-full">
            <thead>
              <tr>
                <th className={thClass}>User</th>
                <th className={thClass}>Role</th>
                <th className={thClass}>Status</th>
                <th className={thClass}>Created</th>
                <th className={thClass} />
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {users.data.items.map((u) => (
                <tr key={u.id}>
                  <td className={tdClass}>
                    <div className="font-medium text-slate-900">
                      {u.email} {u.id === me?.id && <Badge tone="blue">you</Badge>}
                    </div>
                    <div className="text-xs text-slate-500">{u.full_name}</div>
                  </td>
                  <td className={tdClass}>
                    {canManage ? (
                      <select
                        className={`${inputClass} w-32`}
                        aria-label={`Role for ${u.email}`}
                        value={u.role}
                        onChange={(e) =>
                          void update(u, { role: e.target.value as RoleName }, `${u.email} is now ${e.target.value}`)
                        }
                      >
                        {ROLES.map((r) => (
                          <option key={r} value={r}>
                            {r}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <Badge tone="blue">{u.role}</Badge>
                    )}
                  </td>
                  <td className={tdClass}>
                    <Badge tone={u.is_active ? "green" : "red"}>{u.is_active ? "active" : "deactivated"}</Badge>
                  </td>
                  <td className={`${tdClass} whitespace-nowrap`}>{formatDate(u.created_at)}</td>
                  <td className={`${tdClass} whitespace-nowrap text-right`}>
                    <div className="flex justify-end gap-2">
                      <Button small onClick={() => setGrantsFor(u)}>
                        Access
                      </Button>
                      {canManage && (
                        <Button
                          small
                          variant={u.is_active ? "danger" : "secondary"}
                          onClick={() =>
                            void update(
                              u,
                              { is_active: !u.is_active },
                              `${u.email} ${u.is_active ? "deactivated" : "activated"}`,
                            )
                          }
                        >
                          {u.is_active ? "Deactivate" : "Activate"}
                        </Button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {users.data && (
          <Pagination total={users.data.total} limit={PAGE_SIZE} offset={offset} onChange={setOffset} />
        )}
      </Card>

      {roles.data && (
        <Card title="Roles" className="mt-6">
          <ul className="divide-y divide-slate-100">
            {roles.data.map((role) => (
              <li key={role.name} className="p-4">
                <div className="text-sm font-medium text-slate-900">{role.name}</div>
                <div className="text-sm text-slate-600">{role.description}</div>
                <div className="mt-2 flex flex-wrap gap-1">
                  {role.permissions.map((p) => (
                    <Badge key={p}>{p}</Badge>
                  ))}
                </div>
              </li>
            ))}
          </ul>
        </Card>
      )}

      {creating && (
        <CreateUserModal
          onClose={() => setCreating(false)}
          onCreated={() => {
            setCreating(false);
            users.reload();
          }}
        />
      )}
      {grantsFor && <GrantsDrawer user={grantsFor} canManage={canManage} onClose={() => setGrantsFor(null)} />}
    </>
  );
}
