# Domain Rule Pack: Cross-Language UI & Wire Synchronization (`ui-wire-sync`)

> **Activated by `scoring.json` tags:** `ui-boundary`, `cross-sovereignty`, `web-static`

## 1. Core Invariants
1. **Zero External CDNs:** Static HTML, JS, and CSS assets (`**/ui/**`, `**/static/**`) must be 100% self-contained for air-gapped and user-space operation. External `<script src="http(s)://...">`, `<link href="http(s)://...">`, or `@import url("http(s)://...")` references are strictly banned.
2. **Exact OpenAPI Route, Verb & Property Parity:** Untyped frontend code (`JS`/`HTML`) is a sovereignty boundary. Every `fetch()` / `XMLHttpRequest` path and HTTP method must exist in `openapi/*.json` `paths`, and every read/written JSON DTO property name must exactly match `components.schemas` (`camelCase`).
3. **HTML Embedded JSON XSS Safety:** Whenever static HTML generators embed JSON payloads inside `<script>` blocks (e.g., `catalog.html` or Confluence HTML cards), escape `</script>` sequences (`json_str.replace("</", "<\\/")`) to prevent script-tag breakout XSS.
4. **Non-Vacuous Automated Sync Verification:** Automated UI-to-OpenAPI tests must verify both (a) static AST/token extraction against `openapi.json` with a positive match floor (`matched_routes > 0` and `matched_properties > 0` so zero-match regexes never vacuously pass) and (b) live HTTP handler response validation against the OpenAPI response schema.

