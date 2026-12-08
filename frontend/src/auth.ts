// Sign-in with the Cognito hosted UI, authorization code flow with PKCE.
// PKCE lets a browser page (which cannot keep a secret) prove it started the
// login: we send a hash of a random verifier up front and the verifier later.
// Only fetch and Web Crypto are used. No Amplify.

import { loadConfig } from "./config";

const TOKENS_KEY = "lmb.tokens";
const VERIFIER_KEY = "lmb.pkce.verifier";
const STATE_KEY = "lmb.pkce.state";

interface Tokens {
  idToken: string;
  refreshToken?: string;
  // epoch milliseconds when the id token stops being valid
  expiresAt: number;
}

// The redirect URI must match an allowed callback URL on the app client.
// It is this page without query or hash.
function redirectUri(): string {
  return location.origin + location.pathname;
}

function base64url(bytes: Uint8Array): string {
  let binary = "";
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function randomString(byteLength: number): string {
  return base64url(crypto.getRandomValues(new Uint8Array(byteLength)));
}

// code_challenge = base64url(sha256(verifier)), per RFC 7636
async function challengeFor(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(verifier),
  );
  return base64url(new Uint8Array(digest));
}

function readTokens(): Tokens | null {
  const raw = sessionStorage.getItem(TOKENS_KEY);
  return raw ? (JSON.parse(raw) as Tokens) : null;
}

function writeTokens(tokens: Tokens): void {
  // sessionStorage: cleared when the tab closes. See README for the trade-off.
  sessionStorage.setItem(TOKENS_KEY, JSON.stringify(tokens));
}

// Start the login. The browser leaves this page and comes back to redirectUri().
export async function signIn(): Promise<void> {
  const cfg = await loadConfig();
  const verifier = randomString(48);
  const state = randomString(16);
  sessionStorage.setItem(VERIFIER_KEY, verifier);
  sessionStorage.setItem(STATE_KEY, state);

  const url = new URL("/oauth2/authorize", cfg.cognitoDomain);
  url.search = new URLSearchParams({
    response_type: "code",
    client_id: cfg.cognitoClientId,
    redirect_uri: redirectUri(),
    scope: "openid profile",
    state,
    code_challenge: await challengeFor(verifier),
    code_challenge_method: "S256",
  }).toString();
  location.assign(url);
}

async function postToken(form: Record<string, string>): Promise<Tokens> {
  const cfg = await loadConfig();
  const res = await fetch(`${cfg.cognitoDomain}/oauth2/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: cfg.cognitoClientId, ...form }),
  });
  if (!res.ok) throw new Error(`token request failed: HTTP ${res.status}`);
  const json = (await res.json()) as {
    id_token: string;
    refresh_token?: string;
    expires_in: number;
  };
  return {
    idToken: json.id_token,
    // refresh grants may omit a new refresh token, so keep the old one
    refreshToken: json.refresh_token ?? readTokens()?.refreshToken,
    expiresAt: Date.now() + json.expires_in * 1000,
  };
}

// If the URL carries ?code=..., finish the login. Returns true when it did.
export async function finishSignInIfRedirected(): Promise<boolean> {
  const params = new URLSearchParams(location.search);
  const code = params.get("code");
  if (!code) return false;

  const verifier = sessionStorage.getItem(VERIFIER_KEY);
  const expectedState = sessionStorage.getItem(STATE_KEY);
  // one-shot values: drop them whatever happens next
  sessionStorage.removeItem(VERIFIER_KEY);
  sessionStorage.removeItem(STATE_KEY);
  history.replaceState(null, "", location.pathname);

  if (!verifier || params.get("state") !== expectedState) {
    throw new Error("sign-in state did not match. start sign-in again.");
  }
  writeTokens(
    await postToken({
      grant_type: "authorization_code",
      code,
      redirect_uri: redirectUri(),
      code_verifier: verifier,
    }),
  );
  return true;
}

// Return a valid id token, refreshing it when it is close to expiry.
// Returns null when the user must sign in again.
export async function getIdToken(): Promise<string | null> {
  const tokens = readTokens();
  if (!tokens) return null;
  const almostExpired = tokens.expiresAt - Date.now() < 60_000;
  if (!almostExpired) return tokens.idToken;
  if (!tokens.refreshToken) return null;

  try {
    const fresh = await postToken({
      grant_type: "refresh_token",
      refresh_token: tokens.refreshToken,
    });
    writeTokens(fresh);
    return fresh.idToken;
  } catch {
    sessionStorage.removeItem(TOKENS_KEY);
    return null;
  }
}

export async function signOut(): Promise<void> {
  const cfg = await loadConfig();
  sessionStorage.removeItem(TOKENS_KEY);
  const url = new URL("/logout", cfg.cognitoDomain);
  url.search = new URLSearchParams({
    client_id: cfg.cognitoClientId,
    logout_uri: redirectUri(),
  }).toString();
  location.assign(url);
}
