# mcp

Use the tools and resources of remote **MCP servers** from un. Each tool a configured server lists becomes an ordinary un tool, judged by un's permission gate like any other, and a call that is allowed goes to that server and comes back as the call's result. How the client works inside is set out in [MCP plugin](../../../docs/wiki/un/mcp.md).

An **aftermarket** plugin: a separate distribution that declares the `un.plugins` entry-point group. Installing it is not enough to run it — un loads it only once `.un/config.toml` names it in `enable_plugin`.

## What it speaks

- Streamable HTTP over `http` or `https` URLs, at protocol version `2026-07-28` or, for a server that rejects it, the `initialize` handshake of `2025-11-25`, `2025-06-18`, `2025-03-26` or `2024-11-05`.
- HTTP+SSE, for a server whose URL answers a POST with a 4xx other than 401 or 403: a GET stream held for the session, whose announced POST endpoint must be on the URL's origin, else the server is refused. A stream that ends leaves the server's tools failing until the next session.
- No stdio: the plugin never launches a local server.
- Bearer-token authentication, or none.
- Tools and resources. Text results and `structuredContent` come back as text; a PNG, JPEG, GIF or WebP image becomes an image block and a PDF blob a document block, each up to 5 MiB of base64; a `text/*`, JSON, XML, YAML or JavaScript blob comes back as its UTF-8 text; any other medium, or one over the cap, becomes a text line naming it. A result holding media sends all its text as one block ahead of every media block.

The client is the standard library alone, so it adds no dependency to the runtime.

## Install

With any Python 3.11 or later, on Windows, Linux or macOS:

```sh
python /path/to/mcp/install.py <project>
```

`<project>` defaults to the current directory. The script finds the runtime (the un_home path its `un_home` key names, else the project when it holds un's runtime, else `~/.local/share/un`; `--runtime PATH` overrides), copies this folder to `<runtime>/src/un/plugins/mcp`, pins it there, runs `pixi install`, and only then runs `un plugins enable mcp`. A reinstall keeps the installed `mcp.toml` rather than the shipped one, so the servers configured there survive it.

A project deployed with `un deploy` can also list this folder in `<project>/deploy/plugins.txt`, one line; every `python install.py` in `<project>/deploy/` then copies, pins and enables it, so a rebuild keeps it.

To do it by hand instead:

1. Copy this folder to `<runtime>/src/un/plugins/mcp`.
2. Under `[pypi-dependencies]` in `<runtime>/pixi.toml`, add `un-mcp = { path = "src/un/plugins/mcp", editable = true }`.
3. Install: `pixi install` in the runtime, or on the container route `python install.py` in `<project>/deploy/`.
4. Enable: `python run.py plugins enable mcp` on the container route, else `un plugins enable mcp` in the project. The plugin name is `mcp`; the distribution is `un-mcp`.

## Configure servers

Servers are listed in either of two files, or both:

| File | Servers it serves |
| --- | --- |
| `mcp.toml` beside the installed `un_mcp.py` | every project on that runtime |
| `.un/mcp.toml` in the project | that project only |

Each server is one `[[server]]` table:

```toml
[[server]]
url = "https://api.example.com/mcp"
timeout = 60
```

`url` is required and must be an `http` or `https` URL with a host. `timeout` is optional: the seconds a tool call may take, 60 by default. No other key is accepted.

**Server names are derived, not written.** A server's name is its URL's host, lower-cased, with every character outside `a-z0-9` turned into `-` and repeated `-` folded, then `-<port>` when the URL states a port: `https://api.example.com/mcp` is `api-example-com`, and `http://127.0.0.1:8000/mcp` is `127-0-0-1-8000`. When an earlier entry already has that name, the URL's path is added the same way (`api-example-com-mcp`); an entry whose name is still taken is skipped. Every name is printed in one launch note, `mcp: <name> <- <url> (runtime|project)`.

**The runtime file is read first.** A project entry at the same URL as a runtime entry is skipped, with a warning naming both. A project entry that only shares a runtime server's name takes the path-suffixed name, so it never receives the runtime server's token.

**A faulty file or entry never stops un.** A file that is not valid TOML or UTF-8, or holds anything besides `[[server]]` tables, is skipped with a launch warning naming it. An entry with an unknown key, a bad `url` or a `timeout` that is not a positive number is skipped with a warning naming the file, the entry's position and its URL.

## Tokens

A server's bearer token goes in its own file under `.un/oauth/`:

```
.un/oauth/mcp-<server>.credentials.json
```

```json
{"token": "<the token>"}
```

Give it mode 0600 (`chmod 600`). The token never goes in `mcp.toml`.

| A server from | Reads its token file from |
| --- | --- |
| the runtime `mcp.toml` | un_home's `.un/oauth/`, then the project's |
| the project's `.un/mcp.toml` | the project's `.un/oauth/` only |

The first file found is used. The store order is the stock `oauth` plugin's, set out in [The store](../../../docs/wiki/un/authentication.md#the-store); with `oauth` disabled, every server reads the project's `.un/oauth/` only, and un says so once.

- **No file:** the server is called with no `Authorization` header.
- **A file with no `token`** (empty, not JSON, or missing the key): the server is skipped, with an error naming the file.
- **A file readable by group or others:** it is used, with a warning naming it.

The token is sent as `Authorization: Bearer <token>` only to the server's own origin (scheme, host and port). A redirect within that origin is followed, except a 307 or 308, which comes back as an error; a redirect to any other origin is refused with an error naming the server. When a server answers 401 or 403, the file is read again and the request resent once if the token changed, so a replaced token takes effect without a restart. A refusal comes back as an error naming the server, its URL, the token file (or the files looked for) and the HTTP status, never the token. The token's value is replaced by `[mcp token withheld]` in every result and message the plugin produces, and it never enters the environment of a `Bash` child.

## Using the tools

Each tool is named `<server>__<tool>`, for example `api-example-com__search`, and its description starts `[MCP <server>]`. A name that a provider would refuse (characters outside `A-Za-z0-9_-`, or over 64 characters) has those characters turned into `_`, is cut to fit, and ends with `_` and 8 hex characters of a digest, so two tools never share a name. A tool whose name another tool already holds is skipped, with a warning naming both. An argument a server calls `background` or `session` is renamed with trailing underscores (`background_`), since un keeps those names for itself.

**Resources.** A server whose capabilities declare `resources` also gets two tools once its tools are listed: `<server>__list_resources` returns one page of its resources, plus all its resource templates, every page of them, on a call without a cursor, as JSON, and takes a `cursor` for the next page; `<server>__read_resource` takes a `uri` and returns that resource's text, or an image or PDF as a block. When the server lists a tool of the same name, the resource tool takes the digest form instead. Both names are fixed when first registered, so a server tool listed later under one of them takes the digest form itself.

**Cancelling.** A cancelled call returns at once with `the call was cancelled` and cancels its request on the server: at `2026-07-28` by dropping the connection, and on the handshake era and HTTP+SSE also by sending `notifications/cancelled` on a fresh connection.

**Timing.** The servers are contacted when the session starts, not when `un plugins` or another verb that opens no session runs. The first prompt waits at most 3 s in total for them; a server that answers later joins on a later prompt, and chat goes on meanwhile. Each discovery request may take 20 s before it is reported as `no reply within 20 s` and retried; a tool call may take the entry's `timeout`. Each prompt after the first re-lists every connected server's tools, waiting at most 3 s, as does a server's `list_changed` notification; a tool the server no longer lists is hidden from the model, and a re-listed tool takes its current description. A subagent's or fork's prompt re-lists nothing. Dropping `mcp` with `/reload` stops its threads and connections within 1 s, or, for a thread waiting on a request, within 20 s, and re-enabling it registers each tool once.

**Failures.** A server that cannot be reached, refuses, or fails discovery gives a warning naming it, and its tools are absent until discovery succeeds. Discovery is tried again in the background, after 5 s and then at doubling intervals up to 60 s, or, when the token was refused or its file holds no token, once a token file changes; when a retry succeeds a note says so and the tools join on the next prompt. A server that stops mid-session turns each call to its tools into an error result naming it, within the call's timeout, and un carries on. A re-list that fails is reported once, as `refreshing its tools failed` or the server's error, and the last listing stays shown.

**Subagents** reach a server tool by naming `<server>__<tool>` in their `tools:` scope. `/reload` and `un agents` show `no tool named <server>__<tool>` for it until the server's tools have registered.

## Permissions

MCP tools are not pre-approved. A call falls to the session's permission tier unless a rule covers it: under `strict` with no rule it asks, and headless it is refused before the server receives anything. An "always" answer is saved as `Tool(<server>__<tool>)` in `.un/permissions.toml`; on the next launch it applies once the server's tools register, and until then it shows as a launch note. Rules are set out in [Permissions](../../../docs/wiki/un/permissions.md).

## Protecting the configuration

Both files decide where un sends requests, so keep the model from editing them:

- **The runtime `mcp.toml`:** add `mcp` to `[permissions] protect_plugins`. That covers this folder only when the plugin is installed at `<runtime>/src/un/plugins/mcp`, as `install.py` places it.
- **The project's `.un/mcp.toml`:** `[sandbox] confine_un_dir` denies the model writes to `.un/` while the sandbox is enabled. With the sandbox off, nothing protects it beyond the permission tier.

In a container the proxy admits only the hosts in the `hosts` of `.un/permissions.toml`: add each server's `host:port` there on the host, or run `un allow <host>` on the consumer route, as the deploy README's step 6 describes; the proxy reads it at the next request.
