import type { ReactNode } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation } from "react-router-dom";

import { AuthProvider, useAuth } from "./auth/AuthContext";
import Layout, { NAV } from "./components/Layout";
import { Empty, Spinner, ToastProvider } from "./components/ui";
import AgentPage from "./pages/AgentPage";
import ApprovalsPage from "./pages/ApprovalsPage";
import AuditPage from "./pages/AuditPage";
import DashboardPage from "./pages/DashboardPage";
import ExecutionsPage from "./pages/ExecutionsPage";
import LoginPage from "./pages/LoginPage";
import ServersPage from "./pages/ServersPage";
import ToolsPage from "./pages/ToolsPage";
import UsersPage from "./pages/UsersPage";
import type { Permission } from "./types/api";

function RequireAuth({ children }: { children: ReactNode }) {
  const { user, initializing } = useAuth();
  const location = useLocation();
  if (initializing) return <Spinner label="Restoring session…" />;
  if (!user) return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  return <>{children}</>;
}

/** Hides pages the role cannot use. The gateway enforces the same rule on every call. */
function Guard({ permission, children }: { permission: Permission; children: ReactNode }) {
  const { can } = useAuth();
  if (can(permission)) return <>{children}</>;
  const fallback = NAV.find((item) => can(item.permission));
  if (fallback && permission === "metrics:read") return <Navigate to={fallback.to} replace />;
  return <Empty>You do not have permission to view this page.</Empty>;
}

export default function App() {
  return (
    <BrowserRouter>
      <ToastProvider>
        <AuthProvider>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route
              element={
                <RequireAuth>
                  <Layout />
                </RequireAuth>
              }
            >
              <Route
                index
                element={
                  <Guard permission="metrics:read">
                    <DashboardPage />
                  </Guard>
                }
              />
              <Route
                path="servers"
                element={
                  <Guard permission="servers:read">
                    <ServersPage />
                  </Guard>
                }
              />
              <Route
                path="tools"
                element={
                  <Guard permission="tools:read">
                    <ToolsPage />
                  </Guard>
                }
              />
              <Route
                path="executions"
                element={
                  <Guard permission="executions:read">
                    <ExecutionsPage />
                  </Guard>
                }
              />
              <Route
                path="approvals"
                element={
                  <Guard permission="approvals:read">
                    <ApprovalsPage />
                  </Guard>
                }
              />
              <Route
                path="agent"
                element={
                  <Guard permission="agent:run">
                    <AgentPage />
                  </Guard>
                }
              />
              <Route
                path="users"
                element={
                  <Guard permission="users:read">
                    <UsersPage />
                  </Guard>
                }
              />
              <Route
                path="audit"
                element={
                  <Guard permission="audit:read">
                    <AuditPage />
                  </Guard>
                }
              />
              <Route path="*" element={<Empty>Page not found.</Empty>} />
            </Route>
          </Routes>
        </AuthProvider>
      </ToastProvider>
    </BrowserRouter>
  );
}
