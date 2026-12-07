# Changelog

## 1.0.0 - 2026-12-02

### Features
- Makes un an MCP client for remote servers on the `2026-07-28` Streamable HTTP protocol: each tool a server lists becomes the un tool `<server>__<tool>`, judged by the permission gate like any other; servers are `[[server]]` entries in `mcp.toml` and the project's `.un/mcp.toml`, with a per-server bearer token sent only to that server's origin (plan 433, plan 435).
- Reaches older servers through the `initialize` handshake of `2025-11-25`, `2025-06-18`, `2025-03-26` or `2024-11-05`, and over HTTP+SSE where a server needs it (plan 437).
- Serves image, PDF and text content, offers `<server>__list_resources` and `<server>__read_resource` on a server declaring resources, keeps tool lists live, and cancels a call at once on every protocol era (plan 436, plan 496).

### Fixes
- `<server>__list_resources` returns every page of a server's resource templates on a call without `cursor`, where before all but the first page were hidden (issue 1114).
