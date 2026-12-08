// Page wiring: sign in, list kits and sessions, and open one terminal at a time.
// Every piece of text from the API goes in with textContent, never innerHTML.

import { finishSignInIfRedirected, getIdToken, signIn, signOut } from "./auth";
import {
  endSession,
  launchKit,
  listKits,
  listSessions,
  resumeSession,
  SignedOutError,
  type Kit,
  type Session,
  type StartResult,
} from "./api";
import { openTerminal, type TerminalHandle } from "./terminal";

function byId<T extends HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) throw new Error(`missing #${id} in index.html`);
  return el as T;
}

const signInButton = byId<HTMLButtonElement>("sign-in");
const signOutButton = byId<HTMLButtonElement>("sign-out");
const errorLine = byId<HTMLParagraphElement>("error");
const app = byId<HTMLElement>("app");
const kitList = byId<HTMLUListElement>("kits");
const sessionList = byId<HTMLUListElement>("sessions");
const terminalWrap = byId<HTMLElement>("terminal-wrap");
const statusLine = byId<HTMLParagraphElement>("status");
const terminalBox = byId<HTMLElement>("terminal");

let active: TerminalHandle | null = null;

function showError(err: unknown): void {
  errorLine.textContent = err instanceof Error ? err.message : String(err);
  errorLine.hidden = false;
  if (err instanceof SignedOutError) showSignedOut();
}

function clearError(): void {
  errorLine.textContent = "";
  errorLine.hidden = true;
}

function showSignedOut(): void {
  app.hidden = true;
  signOutButton.hidden = true;
  signInButton.hidden = false;
}

function showSignedIn(): void {
  signInButton.hidden = true;
  signOutButton.hidden = false;
  app.hidden = false;
}

// A small button whose click shows any failure in the error line.
function button(
  label: string,
  onClick: () => Promise<void>,
): HTMLButtonElement {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = label;
  b.addEventListener("click", async () => {
    clearError();
    try {
      await onClick();
    } catch (err) {
      showError(err);
    }
  });
  return b;
}

// One list row: a name, a muted detail, and action buttons.
function row(
  name: string,
  detail: string,
  actions: HTMLButtonElement[],
): HTMLLIElement {
  const li = document.createElement("li");
  const label = document.createElement("span");
  label.textContent = name;
  const meta = document.createElement("span");
  meta.className = "muted";
  meta.textContent = detail;
  const group = document.createElement("span");
  group.append(...actions);
  li.append(label, " ", meta, group);
  return li;
}

// Show the terminal for a started or resumed session. One session at a time:
// the previous terminal closes first.
async function attach(started: StartResult, label: string): Promise<void> {
  active?.close();
  active = null;
  terminalWrap.hidden = false;
  statusLine.textContent = label;
  active = await openTerminal({
    container: terminalBox,
    sessionId: started.sessionId,
    endpoint: started.vmEndpointUrl,
    token: started.token,
    onStatus: (text) => {
      statusLine.textContent = text;
    },
    onGiveUp: () => {
      statusLine.textContent += " resume it from the session list.";
    },
  });
}

async function renderKits(): Promise<void> {
  const kits: Kit[] = await listKits();
  kitList.replaceChildren(
    ...kits.map((kit) =>
      row(kit.displayName || kit.slug, kit.slug, [
        button("Launch", async () => {
          const started = await launchKit(kit.slug);
          await attach(started, `launched ${kit.slug}`);
          await renderSessions();
        }),
      ]),
    ),
  );
  if (kits.length === 0) kitList.append(emptyRow("no kits"));
}

async function renderSessions(): Promise<void> {
  const sessions: Session[] = await listSessions();
  sessionList.replaceChildren(
    ...sessions.map((session) =>
      row(session.projectSlug, session.vmStatus ?? "", [
        button("Resume", async () => {
          const started = await resumeSession(session.sessionId);
          await attach(started, `resumed ${session.projectSlug}`);
        }),
        button("End", async () => {
          if (!confirm(`End the ${session.projectSlug} session?`)) return;
          await endSession(session.sessionId);
          await renderSessions();
        }),
      ]),
    ),
  );
  if (sessions.length === 0) sessionList.append(emptyRow("no sessions"));
}

function emptyRow(text: string): HTMLLIElement {
  const li = document.createElement("li");
  li.className = "muted";
  li.textContent = text;
  return li;
}

async function main(): Promise<void> {
  signInButton.addEventListener("click", () => {
    clearError();
    void signIn().catch(showError);
  });
  signOutButton.addEventListener("click", () => {
    void signOut().catch(showError);
  });

  try {
    // Returns true when this load came back from the hosted UI with ?code=.
    await finishSignInIfRedirected();
  } catch (err) {
    showError(err);
  }

  if ((await getIdToken()) === null) {
    showSignedOut();
    return;
  }

  showSignedIn();
  try {
    await Promise.all([renderKits(), renderSessions()]);
  } catch (err) {
    showError(err);
  }
}

void main();
