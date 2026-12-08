// The terminal: xterm.js on screen, a WebSocket to the microVM shell.
//
// Render path, in order:
//   1. wait for web fonts, so xterm measures glyph cells with the real font
//   2. term.open(container) attaches the DOM
//   3. load the WebGL renderer, which draws from a glyph atlas on the GPU.
//      If WebGL is missing or the GPU drops the context, fall back to the
//      built-in renderer instead of showing a blank terminal.
//   4. fit() sizes the grid to the container, and a ResizeObserver refits on
//      every layout change. The new cols and rows go to the pty as JSON.
//
// Input: every keystroke goes to the socket as text. Ctrl+a is not intercepted,
// so it reaches tmux inside the VM as its prefix key.

import "@xterm/xterm/css/xterm.css";
import { Terminal, type ITheme } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import { WebLinksAddon } from "@xterm/addon-web-links";
import { WebglAddon } from "@xterm/addon-webgl";
import { heartbeat } from "./api";

// Catppuccin Mocha for dark and Latte for light. Only the colors that matter
// for shell output are set. xterm fills in the rest.
const DARK: ITheme = {
  background: "#1e1e2e",
  foreground: "#cdd6f4",
  cursor: "#f5e0dc",
  selectionBackground: "#585b7066",
  black: "#45475a",
  red: "#f38ba8",
  green: "#a6e3a1",
  yellow: "#f9e2af",
  blue: "#89b4fa",
  magenta: "#cba6f7",
  cyan: "#94e2d5",
  white: "#bac2de",
};

const LIGHT: ITheme = {
  background: "#eff1f5",
  foreground: "#4c4f69",
  cursor: "#dc8a78",
  selectionBackground: "#acb0be66",
  black: "#5c5f77",
  red: "#d20f39",
  green: "#40a02b",
  yellow: "#df8e1d",
  blue: "#1e66f5",
  magenta: "#8839ef",
  cyan: "#179299",
  white: "#acb0be",
};

// A booting microVM can accept a socket and then drop it. These numbers give a
// new VM roughly a minute to finish booting before the page gives up.
const BOOT_ATTEMPTS = 10;
const RECONNECT_DELAY_MS = 5_000;
const MAX_RECONNECTS = 3;
// the reconnect budget refills after the socket stays up this long
const STABLE_MS = 30_000;
const HEARTBEAT_MS = 60_000;

export interface TerminalOptions {
  container: HTMLElement;
  sessionId: string;
  // vmEndpointUrl and token from the start route
  endpoint: string;
  token: string;
  // one line of status text for the page
  onStatus: (text: string) => void;
  // called once the reconnect budget is spent
  onGiveUp: () => void;
}

export interface TerminalHandle {
  close(): void;
}

function themeNow(): ITheme {
  const explicit = document.documentElement.dataset.theme;
  const prefersLight = matchMedia("(prefers-color-scheme: light)").matches;
  return explicit === "light" || (!explicit && prefersLight) ? LIGHT : DARK;
}

function applyTheme(term: Terminal, container: HTMLElement): void {
  const theme = themeNow();
  term.options.theme = theme;
  container.style.background = theme.background ?? "";
}

// The start route returns a plain host name. The socket needs wss:// and a
// trailing slash, as the microVM shell expects.
function socketUrl(endpoint: string): string {
  let url = endpoint.startsWith("wss://") ? endpoint : `wss://${endpoint}`;
  if (!url.endsWith("/")) url += "/";
  return url;
}

// Auth rides in the subprotocol list, because browsers cannot set headers on a
// WebSocket.
function subprotocols(token: string): string[] {
  return ["lambda-microvms", `lambda-microvms.authentication.${token}`];
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Open one socket. Resolve only if it is still open two seconds later. That
// catches a VM that accepts the handshake and closes right away while booting.
function openOnce(url: string, protocols: string[]): Promise<WebSocket> {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url, protocols);
    ws.binaryType = "arraybuffer";

    const timeout = setTimeout(() => {
      ws.close();
      reject(new Error("timed out"));
    }, 10_000);

    ws.onopen = () => {
      clearTimeout(timeout);
      setTimeout(() => {
        if (ws.readyState === WebSocket.OPEN) resolve(ws);
        else reject(new Error("closed right after open"));
      }, 2_000);
    };
    ws.onclose = (event) => {
      clearTimeout(timeout);
      reject(new Error(`closed with code ${event.code}`));
    };
  });
}

async function connectWithRetry(
  url: string,
  protocols: string[],
  attempts: number,
  onStatus: (text: string) => void,
): Promise<WebSocket> {
  let lastError = "";
  for (let n = 1; n <= attempts; n++) {
    onStatus(
      attempts > 1
        ? `connecting to the microVM (attempt ${n}/${attempts})`
        : "reconnecting to the microVM",
    );
    try {
      return await openOnce(url, protocols);
    } catch (err) {
      lastError = err instanceof Error ? err.message : String(err);
      // back off 2s, 4s, 6s, then 8s between attempts
      if (n < attempts) await sleep(Math.min(n, 4) * 2_000);
    }
  }
  throw new Error(`could not reach the microVM: ${lastError}`);
}

// The VM sends one JSON text frame first. It is not terminal output.
function isSessionInit(text: string): boolean {
  if (!text.startsWith("{")) return false;
  try {
    return (JSON.parse(text) as { type?: string }).type === "session_init";
  } catch {
    return false;
  }
}

function useWebgl(term: Terminal): void {
  try {
    const webgl = new WebglAddon();
    // A lost GL context leaves nothing to draw with. Dispose the addon, and
    // xterm draws with its built-in renderer from then on.
    webgl.onContextLoss(() => webgl.dispose());
    term.loadAddon(webgl);
  } catch (err) {
    console.warn("webgl unavailable, using the default renderer", err);
  }
}

export async function openTerminal(
  opts: TerminalOptions,
): Promise<TerminalHandle> {
  const { container, sessionId, onStatus } = opts;
  const url = socketUrl(opts.endpoint);
  const protocols = subprotocols(opts.token);

  // 1. fonts first, so cell sizes are measured with the final face
  await document.fonts.ready;

  // 2. create and attach
  const term = new Terminal({
    cursorBlink: true,
    fontSize: 14,
    fontFamily: "'JetBrains Mono', 'Fira Code', ui-monospace, monospace",
    theme: themeNow(),
  });
  const fit = new FitAddon();
  term.loadAddon(fit);
  // WebLinksAddon makes URLs clickable. No clipboard addon: it would take
  // OSC 52 copy sequences away from the shell.
  term.loadAddon(new WebLinksAddon());
  term.open(container);
  applyTheme(term, container);

  // 3. GPU renderer, then 4. fit to the box
  useWebgl(term);
  fit.fit();

  // Keep the grid sized to its box. ResizeObserver catches window resizes too.
  const observer = new ResizeObserver(() => fit.fit());
  observer.observe(container);

  // Theme follows the data-theme attribute on <html>.
  const themeWatcher = new MutationObserver(() => applyTheme(term, container));
  themeWatcher.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-theme"],
  });

  // State shared by the callbacks below.
  let current: WebSocket | null = null;
  let closed = false;
  let reconnects = 0;
  let stableTimer: ReturnType<typeof setTimeout> | undefined;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let heartbeatTimer: ReturnType<typeof setInterval> | undefined;

  const sendJson = (message: unknown) => {
    if (current?.readyState === WebSocket.OPEN)
      current.send(JSON.stringify(message));
  };

  // Keystrokes and size changes go to whichever socket is open right now.
  const inputSub = term.onData((data) => {
    if (current?.readyState === WebSocket.OPEN) current.send(data);
  });
  const resizeSub = term.onResize(({ cols, rows }) =>
    sendJson({ type: "resize", cols, rows }),
  );

  function onMessage(event: MessageEvent): void {
    if (typeof event.data === "string") {
      if (!isSessionInit(event.data)) term.write(event.data);
    } else {
      term.write(new Uint8Array(event.data as ArrayBuffer));
    }
  }

  // Spend one reconnect from the budget and try again in five seconds. When
  // the budget is empty, hand control back to the page.
  function retryLater(reason: string): void {
    if (closed) return;
    if (reconnects >= MAX_RECONNECTS) {
      onStatus(`${reason}. reconnect budget spent.`);
      opts.onGiveUp();
      return;
    }
    reconnects++;
    onStatus(`${reason}. reconnecting in 5s (${reconnects}/${MAX_RECONNECTS})`);
    retryTimer = setTimeout(() => void connect(), RECONNECT_DELAY_MS);
  }

  function onLost(code: number): void {
    if (closed) return;
    current = null;
    clearTimeout(stableTimer);
    retryLater(`connection lost (code ${code})`);
  }

  async function connect(): Promise<void> {
    if (closed) return;
    try {
      // the first connect may wait through a boot. later reconnects try once.
      const attempts = reconnects === 0 ? BOOT_ATTEMPTS : 1;
      const ws = await connectWithRetry(url, protocols, attempts, onStatus);
      if (closed) {
        ws.close();
        return;
      }
      ws.onmessage = onMessage;
      ws.onclose = (event) => onLost(event.code);
      current = ws;
      sendJson({ type: "resize", cols: term.cols, rows: term.rows });
      onStatus("connected");
      // after a stable stretch, forget earlier blips
      stableTimer = setTimeout(() => (reconnects = 0), STABLE_MS);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      // the first connect failing means the VM never came up: stop here
      if (reconnects === 0) {
        onStatus(message);
        opts.onGiveUp();
      } else {
        retryLater(message);
      }
    }
  }

  onStatus("starting");
  heartbeatTimer = setInterval(() => {
    heartbeat(sessionId).catch((err) => console.warn("heartbeat failed", err));
  }, HEARTBEAT_MS);
  await connect();

  return {
    close() {
      closed = true;
      clearTimeout(stableTimer);
      clearTimeout(retryTimer);
      clearInterval(heartbeatTimer);
      inputSub.dispose();
      resizeSub.dispose();
      observer.disconnect();
      themeWatcher.disconnect();
      current?.close();
      term.dispose();
      container.replaceChildren();
    },
  };
}
