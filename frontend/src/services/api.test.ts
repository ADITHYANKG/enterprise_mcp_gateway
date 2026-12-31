import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { _resetForTests, api, ApiError, hasStoredSession, onSessionExpired } from "./api";

interface Call {
  url: string;
  method: string;
  authorization: string | null;
  body: unknown;
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const tokens = (n: number) => ({
  access_token: `access-${n}`,
  refresh_token: `refresh-token-number-${n}`,
  token_type: "bearer" as const,
  expires_in: 900,
});

let calls: Call[];

function mockFetch(handler: (call: Call) => Response | Promise<Response>) {
  vi.stubGlobal("fetch", async (url: string, init: RequestInit = {}) => {
    const headers = (init.headers ?? {}) as Record<string, string>;
    const call: Call = {
      url,
      method: init.method ?? "GET",
      authorization: headers.Authorization ?? null,
      body: typeof init.body === "string" ? JSON.parse(init.body) : undefined,
    };
    calls.push(call);
    return handler(call);
  });
}

beforeEach(() => {
  calls = [];
  _resetForTests(tokens(1));
});

afterEach(() => {
  vi.unstubAllGlobals();
  _resetForTests(null);
});

describe("api client", () => {
  it("sends the bearer token and builds query strings without empty values", async () => {
    mockFetch(() => json(200, { items: [], total: 0, limit: 25, offset: 0 }));
    await api.tools({ search: "echo", server_id: undefined, limit: 25, offset: 0 });
    expect(calls[0].url).toBe("/api/v1/tools?search=echo&limit=25&offset=0");
    expect(calls[0].authorization).toBe("Bearer access-1");
  });

  it("refreshes once on 401 and retries the request with the new token", async () => {
    mockFetch((call) => {
      if (call.url.endsWith("/auth/refresh")) return json(200, tokens(2));
      return call.authorization === "Bearer access-2"
        ? json(200, { id: "u1" })
        : json(401, { error: { code: "unauthorized", message: "expired" } });
    });
    await expect(api.me()).resolves.toEqual({ id: "u1" });
    expect(calls.map((c) => c.url)).toEqual([
      "/api/v1/auth/me",
      "/api/v1/auth/refresh",
      "/api/v1/auth/me",
    ]);
    expect(calls[1].body).toEqual({ refresh_token: "refresh-token-number-1" });
    expect(calls[1].authorization).toBeNull();
  });

  it("shares a single refresh between concurrent 401s", async () => {
    mockFetch(async (call) => {
      if (call.url.endsWith("/auth/refresh")) {
        await new Promise((resolve) => setTimeout(resolve, 10));
        return json(200, tokens(2));
      }
      return call.authorization === "Bearer access-2"
        ? json(200, [])
        : json(401, { error: { code: "unauthorized", message: "expired" } });
    });
    await Promise.all([api.servers(), api.roles(), api.prompts()]);
    expect(calls.filter((c) => c.url.endsWith("/auth/refresh"))).toHaveLength(1);
  });

  it("ends the session when the refresh token is rejected, without looping", async () => {
    const expired = vi.fn();
    onSessionExpired(expired);
    mockFetch(() => json(401, { error: { code: "unauthorized", message: "Invalid token" } }));
    await expect(api.me()).rejects.toMatchObject({ status: 401, message: "Invalid token" });
    expect(calls.map((c) => c.url)).toEqual(["/api/v1/auth/me", "/api/v1/auth/refresh"]);
    expect(expired).toHaveBeenCalledTimes(1);
    expect(hasStoredSession()).toBe(false);
  });

  it("keeps the refresh token when the refresh fails transiently", async () => {
    const expired = vi.fn();
    onSessionExpired(expired);
    mockFetch((call) =>
      call.url.endsWith("/auth/refresh")
        ? json(429, { error: { code: "rate_limited", message: "Slow down" } })
        : json(401, { error: { code: "unauthorized", message: "expired" } }),
    );
    await expect(api.me()).rejects.toBeInstanceOf(ApiError);
    expect(hasStoredSession()).toBe(true);
    expect(expired).not.toHaveBeenCalled();
  });

  it("does not try to refresh a failed login", async () => {
    _resetForTests(null);
    mockFetch(() => json(401, { error: { code: "unauthorized", message: "Invalid email or password" } }));
    await expect(api.login("a@example.com", "wrong")).rejects.toMatchObject({
      message: "Invalid email or password",
    });
    expect(calls).toHaveLength(1);
  });

  it("surfaces the gateway's error envelope", async () => {
    mockFetch(() =>
      json(422, {
        error: {
          code: "validation_failed",
          message: "Arguments do not match the tool's input schema",
          request_id: "req-1",
          details: { errors: ["a: required"] },
        },
      }),
    );
    const error = await api.executeTool("t1", {}).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 422,
      code: "validation_failed",
      requestId: "req-1",
      details: { errors: ["a: required"] },
    });
  });

  it("returns the approval outcome for a 202 and undefined for a 204", async () => {
    mockFetch((call) =>
      call.method === "DELETE"
        ? new Response(null, { status: 204 })
        : json(202, { outcome: "approval_required", result: null, approval_request_id: "a1" }),
    );
    await expect(api.executeTool("t1", { id: 1 })).resolves.toMatchObject({
      outcome: "approval_required",
      approval_request_id: "a1",
    });
    expect(calls[0].body).toEqual({ arguments: { id: 1 } });
    await expect(api.deleteServer("s1")).resolves.toBeUndefined();
  });

  it("logout clears local tokens and revokes the refresh token", async () => {
    mockFetch(() => new Response(null, { status: 204 }));
    await api.logout();
    expect(calls[0].url).toBe("/api/v1/auth/logout");
    expect(calls[0].body).toEqual({ refresh_token: "refresh-token-number-1" });
    expect(hasStoredSession()).toBe(false);
  });
});
