// Thin wrappers over the HTTP API. Every call sends the Cognito id token as a
// bearer token. Routes the page calls:
//   ./kits.json (static)          launchable kits, served next to index.html
//   GET    /sessions              list this user's sessions
//   POST   /session/start         launch (body: projectSlug) or resume (body: sessionId)
//   DELETE /sessions/{sessionId}  end a session
//   PATCH  /sessions/{sessionId}  heartbeat (body: lastActiveAt, epoch seconds; the
//                                 server stamps its own time, so this is informational)

import { loadConfig } from "./config";
import { getIdToken } from "./auth";

export interface Kit {
  slug: string;
  displayName: string;
}

export interface Session {
  sessionId: string;
  projectSlug: string;
  vmStatus?: string;
  createdAt?: number;
  lastActiveAt?: number;
}

// What the start route returns. The terminal connects to vmEndpointUrl with token.
export interface StartResult {
  sessionId: string;
  vmEndpointUrl: string;
  token: string;
  createdAt?: number;
}

export class SignedOutError extends Error {}

async function call<T>(
  method: string,
  path: string,
  body?: unknown,
): Promise<T> {
  const cfg = await loadConfig();
  const token = await getIdToken();
  if (!token) throw new SignedOutError("sign in again");

  const res = await fetch(`${cfg.apiEndpoint}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });

  if (res.status === 401) throw new SignedOutError("sign in again");
  if (!res.ok) {
    // keep error text short: it lands in the page
    const text = (await res.text().catch(() => "")).slice(0, 200);
    throw new Error(
      `${method} ${path} failed: HTTP ${res.status} ${text}`.trim(),
    );
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

// kits are static config, so they ship with the site instead of going through the API
export async function listKits(): Promise<Kit[]> {
  const res = await fetch("./kits.json", { cache: "no-store" });
  if (!res.ok)
    throw new Error(
      `kits.json not found (HTTP ${res.status}). deploy copies it.`,
    );
  const body = (await res.json()) as Kit[] | { kits: Kit[] };
  return Array.isArray(body) ? body : body.kits;
}

export async function listSessions(): Promise<Session[]> {
  const body = await call<Session[] | { sessions: Session[] }>(
    "GET",
    "/sessions",
  );
  return Array.isArray(body) ? body : body.sessions;
}

export function launchKit(projectSlug: string): Promise<StartResult> {
  return call<StartResult>("POST", "/session/start", { projectSlug });
}

export function resumeSession(sessionId: string): Promise<StartResult> {
  return call<StartResult>("POST", "/session/start", { sessionId });
}

export async function endSession(sessionId: string): Promise<void> {
  await call<void>("DELETE", `/sessions/${encodeURIComponent(sessionId)}`);
}

export async function heartbeat(sessionId: string): Promise<void> {
  await call<void>("PATCH", `/sessions/${encodeURIComponent(sessionId)}`, {
    lastActiveAt: Math.floor(Date.now() / 1000),
  });
}
