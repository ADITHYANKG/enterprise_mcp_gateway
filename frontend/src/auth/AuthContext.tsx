import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";

import { api, hasStoredSession, onSessionExpired, refreshSession } from "../services/api";
import type { Permission, User } from "../types/api";

interface AuthState {
  user: User | null;
  /** True until the stored session (if any) has been restored. */
  initializing: boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  /** UI hint only: every action is authorized again by the gateway. */
  can: (permission: Permission) => boolean;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [initializing, setInitializing] = useState(true);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        if (hasStoredSession() && (await refreshSession())) {
          const me = await api.me();
          if (!cancelled) setUser(me);
        }
      } catch {
        // Stay logged out.
      } finally {
        if (!cancelled) setInitializing(false);
      }
    })();
    const unsubscribe = onSessionExpired(() => setUser(null));
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, []);

  const login = useCallback(async (email: string, password: string) => {
    await api.login(email, password);
    setUser(await api.me());
  }, []);

  const logout = useCallback(async () => {
    await api.logout();
    setUser(null);
  }, []);

  const value = useMemo<AuthState>(
    () => ({
      user,
      initializing,
      login,
      logout,
      can: (permission) => user?.permissions.includes(permission) ?? false,
    }),
    [user, initializing, login, logout],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const context = useContext(AuthContext);
  if (!context) throw new Error("useAuth must be used inside AuthProvider");
  return context;
}
