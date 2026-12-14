# Domain Rule Pack: Local IPC & Loopback Daemon Security (`loopback-and-ipc`)

> **Activated by `scoring.json` tags:** `network-risky`, `loopback-http-ui`, `local-ipc`

## 1. Core Principle: Loopback Is Not an Authentication Boundary
Every browser tab open on a user's machine can issue cross-origin HTTP requests and DNS-rebinding attacks against `http://127.0.0.1:{port}` and `http://localhost:{port}`. Local listeners must enforce explicit transport and authentication controls.

## 2. IPC Transport Hierarchy
1. **Tier 1 — Greenfield Non-Browser Local IPC:** Prefer OS-native local transports (`Named Pipes` on Windows / `Unix Domain Sockets` on POSIX with current-user ACLs) when designing *new* local bridges that do not require browser access or wire compatibility with an existing TCP SDK.
2. **Tier 2 — Machine-to-Machine Loopback TCP (Existing TCP SDK Graduation Compatibility):** When ephemeral loopback TCP (`127.0.0.1:0`) is required to preserve wire compatibility with an existing TCP-based SDK (`IPC_PORT`):
   - **Mandatory Per-Process Token:** Require `X-IPC-Token` / `Authorization: Bearer` on all non-health routes (`HTTP 401` on missing/invalid token), injected via stdin pipe (`IPC_STDIN_ENABLED=1`) or process environment.
   - **Strict `Host` Allowlist (Anti-DNS-Rebinding):** Reject (`HTTP 403`) any request whose `Host` header is not literally `127.0.0.1:{port}` or `[::1]:{port}`.
   - **Browser Traffic Rejection:** Immediately reject (`HTTP 403`) any request bearing browser `Origin` or `Sec-Fetch-*` headers.
3. **Tier 3 — Browser-Accessible Local Management UI:**
   - **Fragment-to-Cookie Session Bootstrap:** Launch the browser with a one-time token in the URL `#fragment` (never `?token=` in query strings), exchanged via `POST /api/v1/auth/session` for an `HttpOnly; SameSite=Strict` session cookie plus an `X-CSRF-Token` header requirement on all mutating verbs (`POST`, `PUT`, `DELETE`, `PATCH`).
   - **Strict `Host` & `Origin` Verification:** Reject any mutating request whose `Host` or `Origin` does not match the bound `http://127.0.0.1:{port}` origin.
   - **Zero Wildcard CORS:** `Access-Control-Allow-Origin: *` is strictly prohibited on loopback daemons.

