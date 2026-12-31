import { NavLink, Outlet } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import type { Permission } from "../types/api";
import { Badge, Button } from "./ui";

interface NavItem {
  to: string;
  label: string;
  permission: Permission;
}

export const NAV: NavItem[] = [
  { to: "/", label: "Dashboard", permission: "metrics:read" },
  { to: "/servers", label: "MCP Servers", permission: "servers:read" },
  { to: "/tools", label: "Tool Explorer", permission: "tools:read" },
  { to: "/executions", label: "Execution Logs", permission: "executions:read" },
  { to: "/approvals", label: "Approval Center", permission: "approvals:read" },
  { to: "/agent", label: "Agent", permission: "agent:run" },
  { to: "/users", label: "User Management", permission: "users:read" },
  { to: "/audit", label: "Audit Log", permission: "audit:read" },
];

export default function Layout() {
  const { user, logout, can } = useAuth();
  return (
    <div className="flex min-h-screen bg-slate-50 text-slate-900">
      <aside className="flex w-60 shrink-0 flex-col border-r border-slate-200 bg-white">
        <div className="border-b border-slate-200 px-5 py-4">
          <div className="text-sm font-semibold text-slate-900">Enterprise MCP Gateway</div>
          <div className="text-xs text-slate-500">Control plane</div>
        </div>
        <nav className="flex-1 space-y-0.5 p-3" aria-label="Main">
          {NAV.filter((item) => can(item.permission)).map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.to === "/"}
              className={({ isActive }) =>
                `block rounded-md px-3 py-2 text-sm font-medium ${
                  isActive ? "bg-indigo-50 text-indigo-700" : "text-slate-600 hover:bg-slate-100"
                }`
              }
            >
              {item.label}
            </NavLink>
          ))}
        </nav>
        {user && (
          <div className="border-t border-slate-200 p-4">
            <div className="truncate text-sm font-medium text-slate-800" title={user.email}>
              {user.full_name || user.email}
            </div>
            <div className="mb-3 mt-1 flex items-center gap-2">
              <Badge tone="blue">{user.role}</Badge>
              <span className="truncate text-xs text-slate-500">{user.email}</span>
            </div>
            <Button small className="w-full" onClick={() => void logout()}>
              Sign out
            </Button>
          </div>
        )}
      </aside>
      <main className="min-w-0 flex-1 px-8 py-6">
        <Outlet />
      </main>
    </div>
  );
}
