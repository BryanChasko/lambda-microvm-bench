# frontend

A small static page that signs in with Amazon Cognito, lists kits and sessions
from the API, and opens an xterm.js terminal on a Lambda MicroVM shell over a
WebSocket. It is a reference build. It leaves out the features of the full
bench page (persona picker, staged prompts, logs, clipboard shortcuts, theme
toggle UI).

## Files

| file                         | job                                                                  |
| ---------------------------- | -------------------------------------------------------------------- |
| `index.html`                 | markup and CSS. Loads `src/main.ts`.                                 |
| `src/main.ts`                | page wiring: sign-in, kit and session lists, one terminal at a time  |
| `src/terminal.ts`            | xterm.js setup, render path, WebSocket connect, reconnect, heartbeat |
| `src/api.ts`                 | HTTP calls with the bearer token                                     |
| `src/auth.ts`                | Cognito hosted UI sign-in with PKCE, token refresh, sign-out         |
| `src/config.ts`              | reads `config.json` at runtime                                       |
| `build.ts`                   | `bun run build.ts` writes `dist/`                                    |
| `public/config.example.json` | shape of `config.json` (placeholder values)                          |

## config.json

Deploy writes `config.json` next to `index.html` in the published site. The
build does not contain it, so one build works in any account.

```json
{
  "apiEndpoint": "https://api.example.invalid/prod",
  "cognitoDomain": "https://auth.example.invalid",
  "cognitoClientId": "replace-with-public-app-client-id"
}
```

- `apiEndpoint`: base URL of the HTTP API, no trailing slash.
- `cognitoDomain`: base URL of the Cognito hosted UI domain.
- `cognitoClientId`: a public app client with no secret. PKCE needs it.

The page sends users back to its own URL with `?code=`. Register that exact
URL as a callback URL on the app client, and register it as a sign-out URL too.
Enable the `authorization code` grant and the `openid` and `profile` scopes.

## API routes the page calls

| method and path                                         | used for                                                               |
| ------------------------------------------------------- | ---------------------------------------------------------------------- |
| `GET ./kits.json` (static, next to index.html)          | kit list with Launch buttons. Accepts an array or `{ "kits": [...] }`. |
| `GET /sessions`                                         | session list. Accepts an array or `{ "sessions": [...] }`.             |
| `POST /session/start` with `{ "projectSlug" }`          | launch a kit. Returns `sessionId`, `vmEndpointUrl`, `token`.           |
| `POST /session/start` with `{ "sessionId" }`            | resume a session. Same response.                                       |
| `DELETE /sessions/{sessionId}`                          | end a session                                                          |
| `PATCH /sessions/{sessionId}` with `{ "lastActiveAt" }` | heartbeat, once a minute while a terminal is open                      |

Each call sends `Authorization: Bearer <id token>`. A 401 signs the user out of
the page.

## Sign-in

`src/auth.ts` runs the authorization code flow with PKCE, using `fetch` and Web
Crypto only:

1. The page makes a random verifier and sends its SHA-256 hash (the challenge)
   to `/oauth2/authorize`, with a random `state`.
2. Cognito redirects back with `?code=` and `state`.
3. The page checks `state`, then posts the code and the verifier to
   `/oauth2/token`. The verifier proves that this page started the login.

Tokens live in `sessionStorage`. The tab keeps them across reloads and loses
them when it closes. That is safer than `localStorage`, which other pages on
the same origin could read later. The cost: a user signs in again in each new
tab.

## Terminal render path

`src/terminal.ts` does these steps in order:

1. `await document.fonts.ready`. xterm measures a character cell once, when
   `open()` runs. Measuring before the web font loads gives wrong cell sizes.
2. `term.open(container)` attaches the DOM.
3. The WebGL addon draws from a glyph atlas on the GPU, which is several times
   faster than the DOM renderer. If the browser has no WebGL, the `try` skips
   it. If the GPU drops the context, `onContextLoss` disposes the addon and xterm
   draws with its built-in renderer. Nothing is left blank.
4. `fit()` sizes the grid to its box. A `ResizeObserver` calls `fit()` on every
   layout change, which also covers window resizes. Each size change is sent
   to the pty as `{"type":"resize","cols":N,"rows":N}`.

The clipboard addon is not loaded. It takes OSC 52 copy sequences away from the
shell. Copy and paste use the browser's selection and the paste event.

## Keys and tmux

The page sends every keystroke as text, and does not catch Ctrl+a. So Ctrl+a
reaches the shell, and tmux inside the VM treats it as its prefix key.

## WebSocket connection

- URL: the `vmEndpointUrl` from the start route, with `wss://` added when
  missing and a trailing `/`.
- Subprotocols: `["lambda-microvms", "lambda-microvms.authentication.<token>"]`.
  Browsers cannot set headers on a WebSocket, so the token travels here.
- A booting VM can accept a socket and drop it. The first connect tries up to
  10 times, with a 10 second timeout per try. A socket counts as up only if it
  stays open for 2 seconds.
- Incoming binary frames go to `term.write`. The first text frame,
  `session_init`, is skipped. Other text frames are written as is.
- Losing the socket shows a status line and retries after 5 seconds. There are
  3 retries. The budget refills after 30 seconds of a stable connection.

## Build

```sh
cd frontend
bun install
bun run build      # writes dist/
bun run typecheck  # tsc --noEmit
```

`build.ts` runs `Bun.build` on `index.html`, bundles the TypeScript and the xterm
packages, and writes hashed files to `dist/`. The xterm packages are bundled,
so no CDN is needed. To load xterm from a CDN instead, remove the imports in
`src/terminal.ts` and add script tags to `index.html`.

To try the build locally, copy `public/config.example.json` to `dist/config.json`
and fill in real values. Serve `dist/` over `http://localhost` or HTTPS. Cognito
will not redirect to `file://`.

`tsconfig.json` sets `noUncheckedSideEffectImports` to false. The xterm stylesheet
is a side-effect import without type declarations, and bun bundles it.
