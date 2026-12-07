"""
Plugin-name: mcp

MCP client: the tools of the remote MCP servers listed in `mcp.toml` beside this module and in the project's `.un/mcp.toml` become ordinary un tools at the operator session's `SessionStart`, named `<server>__<tool>` (made safe and given a digest where a provider would refuse that), so un's permission gate judges every call before it reaches the server. Servers are spoken to over Streamable HTTP at protocol `2026-07-28`, one self-contained POST per request, falling back to the `initialize` handshake of revisions `2025-11-25` to `2024-11-05` for a server that rejects it, and to the HTTP+SSE transport, a GET stream held for the session whose announced endpoint takes the POSTs, for a server whose URL answers a POST with 404 or 405, with the standard library alone. Each server's bearer token is read from `.un/oauth/mcp-<server>.credentials.json`, in un_home's store then the project's for a runtime server and in the project's alone for a project one, and is sent only to that server's own origin; its value is replaced by `MASK` in every text the plugin returns or reports, and never enters the environment. A server offering resources also gets `<server>__list_resources` and `<server>__read_resource`. Image and PDF content become un content blocks and other media become text lines. Each prompt after the first, and each `list_changed`, re-lists a server's tools. Dropping the plugin stops its threads and connections within `POLL`. A cancelled call cancels its MCP request."""

from __future__ import annotations

import base64
import hashlib
import http.client
import itertools
import json
import re
import socket
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from un import (
    BACKGROUND,
    OAUTH,
    UN_DIR,
    Session,
    hook,
    notice,
    on_cancel,
    project_root,
    tool,
    use,
)

UN_PLUGIN = {"description": "MCP client: remote MCP servers' tools and resources as un tools, over Streamable HTTP or HTTP+SSE, with bearer tokens from .un/oauth/"}

RUNTIME = Path(__file__).with_name("mcp.toml")
PROJECT = UN_DIR / "mcp.toml"
CURRENT = "2026-07-28"
DISCOVER = "server/discover"
VERSION_HEADER = "MCP-Protocol-Version"
# A 2026-07-28 server refuses a request whose routing headers disagree with its body.
METHOD_HEADER = "Mcp-Method"
NAME_HEADER = "Mcp-Name"
# The per-request envelope's key prefix under `params._meta`; the protocol version and client capabilities are required.
META = "io.modelcontextprotocol/"
ACCEPT = "application/json, text/event-stream"
# The handshake-era revisions un speaks, newest first; `initialize` offers the first.
HANDSHAKE = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SESSION_HEADER = "Mcp-Session-Id"
# The answer of a server that speaks only the HTTP+SSE transport to a POST at its URL.
MOVED = (404, 405)
CLIENT = {"name": "un-mcp", "version": "0.1.0"}     # rat-tail: pyproject's version restated; reading the package metadata is the upgrade
CONTACT_TIMEOUT = 20.0      # first contact, discovery, listing
CALL_TIMEOUT = 60.0         # default per tool call; `timeout` in a server entry overrides
START_WAIT = 3.0            # SessionStart's total wait across servers, and each later prompt's wait for its refresh; a slower server joins on a later prompt
RETRY_FIRST = 5.0           # a failed discovery's first retry, doubling up to RETRY_CAP
RETRY_CAP = 60.0
# Notifications that set a server's `refresh`.
LIST_CHANGED = ("notifications/tools/list_changed", "notifications/resources/list_changed")
POLL = 1.0                  # how often a worker checks its run is alive
# A malformed reply or an unreadable token file raises these rather than McpError.
MALFORMED = (ValueError, TypeError, KeyError, OSError, RecursionError)
# rat-tail: one cap for a JSON reply and for each server-sent event; a per-server `max_reply` key is the upgrade.
REPLY_LIMIT = 8 * 1024 * 1024
PAGES = 100                 # rat-tail: list pagination stops here; a server with more pages loses the rest, upgrade by following cursors lazily
# Keys un passes a tool itself, so a server property of either name is renamed.
RESERVED = (BACKGROUND, "session")
# A refused bearer token: re-read once, then an error naming its file.
AUTH_REFUSED = (401, 403)
_HEADER_SAFE = re.compile(r"[\x20-\x7e]*")
# Anthropic's tool-use API takes a tool name matching `^[a-zA-Z0-9_-]{1,64}$`, and OpenAI's function calling the same characters up to 64.
NAME_LIMIT = 64
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
# The keys a `[[server]]` table may hold.
KEYS = frozenset({"url", "timeout"})
# Stands in for a token value in every text the plugin returns or reports.
# rat-tail: only the plain value is replaced, so a server echoing it encoded or split gets it through; matching its base64 and percent-encoded forms is the upgrade.
MASK = "[mcp token withheld]"
PDF = "application/pdf"
PDF_SIGNATURE = b"%PDF-"
# Blob types sent to the model as their decoded text, beside every text/* and +json/+xml type.
# rat-tail: a blob is decoded as UTF-8 whatever its charset parameter says, and one that fails to decode keeps its not-shown line; honouring the charset is the upgrade.
TEXT_TYPES = ("application/json", "application/xml", "application/yaml", "application/javascript", "application/x-ndjson")
# Bedrock's per-image cap, measured on the base64 text, as fs.MAX_IMAGE_BYTES is before encoding.
# rat-tail: an image's pixel edge is not checked, so one past a provider's edge limit fails that provider call; downscaling as fs._fitted does is the upgrade.
IMAGE_LIMIT = 5 * 1024 * 1024
# A PDF blob's cap on its base64 text; one over it gets the not-shown line.
# rat-tail: the standard library cannot count a PDF's pages, so one under this cap but past a provider's page limit fails that provider call, a long one is resent with history on every later turn, and a result's media blocks are not counted; counting pages with pypdf as fs._pdf does and refusing past fs.PDF_PAGE_LIMIT is the upgrade.
PDF_LIMIT = IMAGE_LIMIT
NOT_FOUND = -32601          # JSON-RPC: method not found
RESOURCE_VERBS = {"list": "list_resources", "read": "read_resource"}
RESOURCE_TEXT = {
    "list": "Lists this server's resources and, on the first page, its resource templates, as JSON; pass `cursor` the nextCursor of a previous call for the next page.",
    "read": "Reads one of this server's resources by its URI.",
}
RESOURCE_SCHEMAS = {
    "list": {"type": "object", "properties": {"cursor": {"type": "string", "description": "nextCursor from a previous call"}}},
    "read": {"type": "object", "properties": {"uri": {"type": "string"}}, "required": ["uri"]},
}


class McpError(Exception):
    """A server refused or failed a request; the message names the server. `status` is the HTTP status a server rejected the request with, 200 for a JSON-RPC error in a 2xx reply, and None when it gave no answer. `token` marks a refused token or a token file holding none, which a retry cannot mend until a token file changes. `code` is the JSON-RPC error code a server answered with."""

    def __init__(self, text: str, *, status: int | None = None, token: bool = False, code: int | None = None) -> None:
        super().__init__(text)
        self.status = status
        self.token = token
        self.code = code


@dataclass(frozen=True)
class Entry:
    """One configured server; `scope` is "runtime" or "project"."""

    name: str
    url: str
    timeout: float
    scope: str


def _slug(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]", "-", text.lower())).strip("-")


def _read(path: Path, scope: str, held: dict[str, str] | None = None) -> list[Entry]:
    """The valid `[[server]]` tables of `path`, none when it is absent; never raises, since a faulty file or entry is a launch notice naming it and is skipped. A server's name is its host, slugged, then `-<port>` when the URL states one, then `-<url path>` when an earlier entry of the file or of `held` (name -> URL of servers already read) has that name; an entry at a URL `held` holds is skipped."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        notice(f"mcp: {path}: not read, {type(exc).__name__}: {exc}; skipped")
        return []
    tables = data.get("server", [])
    if set(data) - {"server"} or not isinstance(tables, list) or not all(isinstance(table, dict) for table in tables):
        notice(f"mcp: {path}: must hold only `server`, an array of tables; skipped")
        return []
    held = held or {}
    entries, taken = [], set(held)
    for index, table in enumerate(tables, 1):
        url, timeout = table.get("url"), table.get("timeout", CALL_TIMEOUT)
        where = f"mcp: {path}: server {index}" + (f" ({url})" if isinstance(url, str) else "")
        if unknown := sorted(set(table) - KEYS):
            notice(f"{where}: unknown key {', '.join(unknown)}; skipped")
            continue
        parts = port = None
        if isinstance(url, str):
            try:
                parts = urllib.parse.urlsplit(url)
                port = parts.port
            except ValueError:
                parts = None
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
            notice(f"{where}: `url` must be an http or https URL with a host; skipped")
            continue
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < float("inf"):
            notice(f"{where}: `timeout` must be a positive number of seconds; skipped")
            continue
        if (same := next((name for name, held_url in held.items() if held_url == url), None)) is not None:
            notice(f"mcp: the project's {url} is the runtime's server {same}; the project entry is skipped")
            continue
        name = _slug(parts.hostname) + (f"-{port}" if port else "")
        if name in taken:
            name = _slug(f"{name}-{parts.path}")
        if name in taken:
            notice(f"{where}: derives the name {name}, which an earlier entry has; skipped")
            continue
        taken.add(name)
        entries.append(Entry(name, url, float(timeout), scope))
    return entries


def _configured() -> list[Entry]:
    """The runtime file's servers, then the project's; one file both paths name is read once, as runtime. A project entry at a runtime server's URL is skipped with a notice; any other takes a name no runtime server has, so it is never sent a runtime server's token."""
    project = (project_root() or Path.cwd()) / PROJECT
    entries = _read(RUNTIME, "runtime")
    if project.resolve() != RUNTIME.resolve():
        entries += _read(project, "project", {entry.name: entry.url for entry in entries})
    if entries:
        notice("mcp: " + "; ".join(f"{entry.name} <- {entry.url} ({entry.scope})" for entry in entries), fault=False)
    return entries


SERVERS: tuple[Entry, ...] = tuple(_configured())


@dataclass(eq=False)
class Tool:
    """One published server tool; never mutated once published."""

    raw: str
    description: str
    schema: dict
    renames: dict[str, str]     # un key -> the server's key


@dataclass(eq=False)
class Call:
    """One request in flight: the sockets its connections opened, so another thread can shut them, its JSON-RPC id once sent, and whether it was cancelled."""

    ident: int | None = None
    held: list = field(default_factory=list)
    cancelled: bool = False

    def shut(self) -> None:
        for sock in tuple(self.held):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass    # one already closed is the expected case


@dataclass(eq=False)
class Server:
    entry: Entry
    # un name -> Tool; replaced whole, never mutated, so a reader on another thread sees one listing.
    tools: dict[str, Tool] = field(default_factory=dict)
    ready: threading.Event = field(default_factory=threading.Event)
    # The bearer token, the file it came from, and every file looked for, as `_token` last read them; `paths` is empty until then.
    token: str | None = None
    token_path: Path | None = None
    paths: list[Path] = field(default_factory=list)
    # Every token value read for this server.
    secrets: set[str] = field(default_factory=set)
    # The failure last reported for this server, "" once it has answered since.
    failure: str = ""
    # The protocol version spoken, CURRENT or one of HANDSHAKE; None until connected.
    version: str | None = None
    # The handshake's `Mcp-Session-Id`, sent back on every later request.
    session_id: str | None = None
    # HTTP+SSE: the POST URL the stream announced, the held stream (None once it ends), and request id -> [answered, reply].
    endpoint: str | None = None
    stream: object | None = None
    pending: dict[int, list] = field(default_factory=dict)
    # Whether the server declared the `resources` capability when it was last reached.
    resources: bool = False
    # Resource kind -> its un name, set at the first publish and never changed.
    resource_names: dict[str, str] = field(default_factory=dict)
    # Set to have the worker re-list; `listed` is set after each re-list.
    refresh: threading.Event = field(default_factory=threading.Event)
    listed: threading.Event = field(default_factory=threading.Event)
    # Whether the worker has listed once and now waits on `refresh`.
    live: bool = False
    # Requests in flight, the HTTP+SSE GET included.
    calls: set[Call] = field(default_factory=set)


@dataclass(eq=False)
class Run:
    """The operator session's servers, built at its first `SessionStart`; `root` is its project root, and `told` what was reported once."""

    session: Session
    servers: dict[str, Server]
    root: Path
    told: set[str] = field(default_factory=set)
    stop: threading.Event = field(default_factory=threading.Event)
    # Whether the run's first prompt has been submitted; each later one refreshes every live server.
    prompted: bool = False


_RUN: Run | None = None
_MODULE = sys.modules[__name__]
# Registered un name -> (server, kind, raw tool name); kind is `tool`, `list` or `read`, raw "" for the two resource kinds. Written on the operator session's thread only.
_OWNED: dict[str, tuple[str, str, str]] = {}
# Registered un name -> the handler core registered under it, whose `un_meta` description core reads at each model call.
_REGISTERED: dict[str, Callable] = {}
_ids = itertools.count(1)


def _alive(run: Run) -> bool:
    """Whether `run`'s workers go on: its session has not ended and this module has not been dropped, which `/reload` does by popping it from sys.modules."""
    return not run.stop.is_set() and sys.modules.get(__name__) is _MODULE


def _schema(given) -> tuple[dict, dict[str, str]]:
    """`given` as a un tool schema, and each renamed property's un key -> the server's key. A schema that is no object takes no arguments."""
    if not isinstance(given, dict) or given.get("type") != "object":
        return {"type": "object", "properties": {}}, {}
    properties = given.get("properties")
    if not isinstance(properties, dict):
        return given, {}
    renames = {}
    for key in RESERVED:
        if key in properties:
            new = key + "_"
            while new in properties or new in renames:
                new += "_"
            renames[new] = key
    if not renames:
        return given, {}
    back = {server: un for un, server in renames.items()}
    schema = {**given, "properties": {back.get(key, key): value for key, value in properties.items()}}
    if isinstance(given.get("required"), list):
        schema["required"] = [back.get(key, key) for key in given["required"]]
    return schema, renames


def _digest_name(name: str, key: str) -> str:
    """`name` cut to fit, then `_` and a digest of `key`."""
    return f"{name[:NAME_LIMIT - 9]}_{hashlib.sha256(key.encode()).hexdigest()[:8]}"


def _tool_name(server: str, raw: str) -> str:
    """`<server>__<raw>` when both provider adaptors accept it, else its unsafe characters as `_`, cut to fit, then `_` and a digest of the plain form, so two raw names never share one."""
    plain = f"{server}__{raw}"
    if len(plain) <= NAME_LIMIT and not _UNSAFE.search(plain):
        return plain
    return _digest_name(_UNSAFE.sub("_", plain), plain)


def _header(value: str) -> str:
    """`value` as an HTTP header carries it: verbatim when printable ASCII without edge whitespace, else in the `=?base64?...?=` form."""
    if _HEADER_SAFE.fullmatch(value) and value == value.strip() and not value.startswith("=?base64?"):
        return value
    return f"=?base64?{base64.b64encode(value.encode('utf-8')).decode('ascii')}?="


def _oversize(entry: Entry) -> McpError:
    return McpError(f"{entry.name} ({entry.url}): reply over {REPLY_LIMIT} bytes; refused")


def _events(response, entry: Entry, deadline: float) -> Iterator[tuple[str, str]]:
    """Each server-sent event in `response` as its `event` name (`message` when it has none) and its data lines joined by newlines; TimeoutError once the monotonic `deadline` passes, since a stream of keep-alives would otherwise never end, and McpError for an event over REPLY_LIMIT."""
    kind, data, size = "message", [], 0
    while raw := response.readline(REPLY_LIMIT + 1):
        if time.monotonic() > deadline:
            raise TimeoutError
        size += len(raw)
        if size > REPLY_LIMIT:
            raise _oversize(entry)
        line = raw.decode("utf-8").rstrip("\r\n")
        name, _, value = line.partition(":")
        if not line:
            if data:
                yield kind, "\n".join(data)
            kind, data, size = "message", [], 0
        elif name == "data":
            data.append(value.removeprefix(" "))
        elif name == "event":
            kind = value.removeprefix(" ")


def _reply(response, ident: int, server: Server, deadline: float):
    """The JSON-RPC message answering request `ident`, from a JSON body or from the event stream read until `deadline`; None when the stream ends without one. A `list_changed` on the stream sets `server`'s `refresh`."""
    entry = server.entry
    kind = response.headers.get_content_type()
    if kind == "application/json":
        if len(body := response.read(REPLY_LIMIT + 1)) > REPLY_LIMIT:
            raise _oversize(entry)
        return json.loads(body)
    if kind != "text/event-stream":
        raise McpError(f"{entry.name} ({entry.url}): answered {kind}, not JSON-RPC")
    # rat-tail: requests the server sends are ignored and time out on its side; answering `ping` is the first upgrade.
    for _, data in _events(response, entry, deadline):
        message = json.loads(data)
        if not isinstance(message, dict):
            continue
        if message.get("method") in LIST_CHANGED:
            server.refresh.set()
        elif "method" not in message and message.get("id") == ident:
            return message
    return None


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, parts.hostname or "", parts.port or {"http": 80, "https": 443}.get(scheme)


class _Redirect(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only within the server's own origin, since the request carries its bearer token."""

    # rat-tail: a POST redirected by 307 or 308 becomes an error result, since `super()` refuses to resend a body; following them for POST is the upgrade.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != req.un_origin:
            fp.close()
            raise McpError(f"{req.un_server}: {req.un_url} redirected to another origin; refused")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.un_server, new.un_url, new.un_origin, new.un_held = req.un_server, req.un_url, req.un_origin, req.un_held
        return new


def _recording(cls, req):
    """`cls` with each socket it connects added to `req.un_held`, so another thread can shut a socket urllib holds."""
    held = req.un_held

    class Recording(cls):
        def connect(self):
            super().connect()
            held.append(self.sock)

    return Recording


class _Http(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_recording(http.client.HTTPConnection, req), req)


class _Https(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_recording(http.client.HTTPSConnection, req), req, context=self._context)


_OPENER = urllib.request.build_opener(_Redirect, _Http, _Https)


def _mask(server: Server, text: str) -> str:
    """`text` with every token value read for `server` replaced by MASK, longest first so a value containing another is replaced whole."""
    for secret in sorted(server.secrets, key=len, reverse=True):
        text = text.replace(secret, MASK)
    return text


def _tell(run: Run, text: str) -> None:
    """Report `text` to the operator once per run, masked for every server."""
    for server in run.servers.values():
        text = _mask(server, text)
    if text not in run.told:
        run.told.add(text)
        run.session.report("mcp", text)


def _fail(run: Run, server: Server, text: str) -> None:
    """Report `text`, which names `server`, masked, unless it is the failure last reported for it."""
    text = _mask(server, text)
    if text != server.failure:
        server.failure = text
        run.session.report("mcp", text)


def _token(run: Run, server: Server) -> None:
    """(Re)read `server`'s bearer token from the first `mcp-<name>.credentials.json` in its store roots; with none there it is called with no `Authorization`. A file holding no token raises McpError naming the file."""
    name, roots = server.entry.name, [run.root]
    if server.entry.scope == "runtime":
        try:
            roots = use("credential", "stores")(run.root)
        except LookupError:
            _tell(run, f"the oauth plugin is disabled; every server's token is read from {run.root / OAUTH}/ only")
    server.paths = [root / OAUTH / f"mcp-{name}.credentials.json" for root in roots]
    server.token = server.token_path = None
    if (path := next((path for path in server.paths if path.exists()), None)) is None:
        return
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        record = None
    token = record.get("token") if isinstance(record, dict) else None
    if not isinstance(token, str) or not token:
        raise McpError(f"{name}: token file {path} holds no 'token'", token=True)
    if path.stat().st_mode & 0o077:
        _tell(run, f"{path} is readable by group or others")
    server.token, server.token_path = token, path
    server.secrets.add(token)


def _refused(server: Server, code: int) -> McpError:
    """The error for a refused request, naming the token's file or the files looked for, never the token."""
    entry = server.entry
    if server.token_path is not None:
        return McpError(f"{entry.name} ({entry.url}) refused the token from {server.token_path} (HTTP {code})", token=True)
    return McpError(f"{entry.name} ({entry.url}) requires a token; none at {' or '.join(str(path) for path in server.paths)} (HTTP {code})", token=True)


def _rejected(server: Server, error: dict, status: int) -> McpError:
    """The error for a JSON-RPC error `server` answered with, masked, carrying the HTTP `status` it came with."""
    return McpError(_mask(server, f"{server.entry.name}: {error.get('code')} {error.get('message')}"), status=status, code=error.get("code"))


def _unanswered(entry: Entry, exc: Exception, timeout: float) -> McpError:
    """The error for a request `entry`'s server did not answer: a timeout, or a connection or protocol failure."""
    if isinstance(exc, TimeoutError):
        return McpError(f"{entry.name}: no reply within {timeout:g} s")
    # The reason is socket or status-line text, never the request's headers.
    reason = getattr(exc, "reason", exc)
    return McpError(f"{entry.name} ({entry.url}): unreachable: {str(reason) or type(reason).__name__}")


def _request(server: Server, url: str, headers: dict, body: bytes | None = None, held: list | None = None) -> urllib.request.Request:
    """A POST of `body` to `url`, or a GET when there is none, carrying `server`'s token and what `_Redirect` checks a redirect against; each socket it connects is added to `held`."""
    entry = server.entry
    if server.token is not None:
        headers = {**headers, "Authorization": f"Bearer {server.token}"}
    request = urllib.request.Request(url, data=body, headers=headers, method="GET" if body is None else "POST")
    request.un_server, request.un_url, request.un_origin = entry.name, entry.url, _origin(entry.url)
    request.un_held = held if held is not None else []
    return request


def _post(server: Server, ident: int | None, body: bytes, headers: dict, timeout: float, call: Call):
    """One POST to `server`, at its HTTP+SSE endpoint once one is held; the JSON-RPC reply, or None when there is none, the POST is a notification (`ident` None), or its reply comes on the stream. An `Mcp-Session-Id` answered before the version is settled is kept. A 401 or 403 is raised as its HTTPError, closed; any other HTTP error is McpError carrying its status; a server that cannot be reached or does not answer within `timeout` is McpError naming it."""
    entry = server.entry
    # rat-tail: one connection per POST; no keep-alive pool. Upgrade: a held `HTTPConnection` per server.
    request = _request(server, server.endpoint or entry.url, headers, body, held=call.held)
    deadline = time.monotonic() + timeout
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            if server.version is None and (assigned := response.headers.get(SESSION_HEADER)):
                server.session_id = assigned
            return None if ident is None or server.endpoint is not None else _reply(response, ident, server, deadline)
    except urllib.error.HTTPError as exc:
        if exc.code in AUTH_REFUSED:
            exc.close()
            raise
        try:
            reply = json.loads(exc.read(REPLY_LIMIT))
        except (ValueError, RecursionError):
            reply = None
        finally:
            exc.close()
        if isinstance(reply, dict) and isinstance(reply.get("error"), dict):
            raise _rejected(server, reply["error"], exc.code) from None
        raise McpError(f"{entry.name} ({entry.url}): HTTP {exc.code}", status=exc.code) from None
    except (OSError, http.client.HTTPException) as exc:
        raise _unanswered(entry, exc, timeout) from None


def _envelope(server: Server, method: str, params: dict, ident: int | None) -> tuple[bytes, dict]:
    """One message's body and headers as `server`'s era carries them: the `2026-07-28` per-request form for `server/discover` and once that era is settled, else the handshake era's, with the negotiated version once settled and the session id the server assigned. `ident` None is a notification."""
    headers = {"Content-Type": "application/json", "Accept": ACCEPT}
    if method == DISCOVER or server.version == CURRENT:
        params = {**params, "_meta": {f"{META}protocolVersion": CURRENT, f"{META}clientCapabilities": {}}}
        headers |= {VERSION_HEADER: CURRENT, METHOD_HEADER: method}
        if method == "tools/call":
            headers[NAME_HEADER] = _header(params["name"])
        elif method == "resources/read":
            headers[NAME_HEADER] = _header(params["uri"])
        # rat-tail: `Mcp-Param-*` headers are not mirrored, so a server tool whose schema declares `x-mcp-header` refuses its calls; mirroring them from the listed schema is the upgrade.
    else:
        if server.version is not None:
            headers[VERSION_HEADER] = server.version
        if server.session_id is not None:
            headers[SESSION_HEADER] = server.session_id
    message = {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}
    if ident is None:
        del message["id"]
    return json.dumps(message).encode("utf-8"), headers


def _exchange(run: Run, server: Server, ident: int | None, body: bytes, headers: dict, timeout: float, call: Call):
    """One POST of `body` to `server`, as `_post` answers it, listed in `server.calls` while it is in flight. A refused token is re-read once, and the request resent only when it changed."""
    server.calls.add(call)
    try:
        try:
            return _post(server, ident, body, headers, timeout, call)
        except urllib.error.HTTPError as exc:
            held = server.token
            _token(run, server)
            if server.token == held:
                raise _refused(server, exc.code) from None
            try:
                return _post(server, ident, body, headers, timeout, call)
            except urllib.error.HTTPError as again:
                raise _refused(server, again.code) from None
    finally:
        server.calls.discard(call)


def _stopped(entry: Entry) -> McpError:
    return McpError(f"{entry.name}: the call was cancelled")


def _send(run: Run, server: Server, method: str, params: dict, *, timeout: float, call: Call | None = None) -> dict:
    """One JSON-RPC request to `server` as part of `call`; its `result`, or McpError naming the server, the cancelled error once `call` is cancelled. A handshake-era server answering 404 to a request on its session is initialised again, once, and the request resent. Over HTTP+SSE the reply is awaited on the held stream."""
    entry, ident = server.entry, next(_ids)
    call = call if call is not None else Call()
    call.ident = ident
    if call.cancelled:
        raise _stopped(entry)
    slot = None
    if server.endpoint is not None:
        # Registered before `stream` is read: `_listen` clears `stream` before it wakes `pending`.
        slot = server.pending[ident] = [threading.Event(), None]
    try:
        if slot is not None and server.stream is None:
            raise McpError(f"{entry.name} ({entry.url}): its event stream has ended")
        try:
            reply = _exchange(run, server, ident, *_envelope(server, method, params, ident), timeout, call)
        except McpError as exc:
            if exc.status != 404 or server.session_id is None or method == "initialize":
                raise
            # rat-tail: the re-handshake takes no lock, so a call sent beside it may go out without the session; a per-server lock is the upgrade.
            _handshake(run, server)
            reply = _exchange(run, server, ident, *_envelope(server, method, params, ident), timeout, call)
        if slot is not None:
            if not slot[0].wait(timeout):
                raise McpError(f"{entry.name}: no reply within {timeout:g} s")
            if (reply := slot[1]) is None:
                raise McpError(f"{entry.name} ({entry.url}): its event stream has ended")
    except Exception:
        # A shut socket surfaces as OSError, a cut JSON body or a missing reply; the cancel is the cause.
        if call.cancelled:
            raise _stopped(entry) from None
        raise
    finally:
        server.pending.pop(ident, None)
    if call.cancelled:
        raise _stopped(entry)
    if not isinstance(reply, dict):
        raise McpError(f"{entry.name} ({entry.url}): no answer to {method}")
    if isinstance(error := reply.get("error"), dict):
        raise _rejected(server, error, 200)
    if not isinstance(result := reply.get("result"), dict):
        raise McpError(f"{entry.name} ({entry.url}): the answer to {method} carries no result")
    return result


def _notify(run: Run, server: Server, method: str, params: dict | None = None) -> None:
    """One notification to `server`; nothing of its answer is read."""
    _exchange(run, server, None, *_envelope(server, method, params or {}, None), CONTACT_TIMEOUT, Call())


def _cancel(run: Run, server: Server, call: Call) -> None:
    """Stop `call` without blocking, since it runs on the thread walking the stop: on a handshake-era or HTTP+SSE server, queue `notifications/cancelled` on a thread of its own and wake an HTTP+SSE waiter; then shut the call's sockets, which on 2026-07-28 is the cancel itself."""
    call.cancelled = True
    if server.version != CURRENT and call.ident is not None:
        threading.Thread(target=_withdraw, args=(run, server, call.ident), name=f"mcp-{server.entry.name}-cancel", daemon=True).start()
    if (slot := server.pending.get(call.ident)) is not None:
        slot[0].set()
    call.shut()


def _withdraw(run: Run, server: Server, ident: int) -> None:
    """Tell `server` request `ident` is cancelled, on a fresh connection the cancelled call's sockets do not include."""
    try:
        _notify(run, server, "notifications/cancelled", {"requestId": ident, "reason": "cancelled by un"})
    except (McpError, OSError, ValueError) as exc:
        _tell(run, f"{server.entry.name}: the cancel of request {ident} was not delivered: {exc}")


def _handshake(run: Run, server: Server) -> None:
    """The handshake-era `initialize` and `notifications/initialized`, settling `server`'s protocol version and any session id."""
    entry = server.entry
    server.version = server.session_id = None
    result = _send(run, server, "initialize", {"protocolVersion": HANDSHAKE[0], "capabilities": {}, "clientInfo": CLIENT}, timeout=CONTACT_TIMEOUT)
    if (version := result.get("protocolVersion")) not in HANDSHAKE:
        raise McpError(f"{entry.name} ({entry.url}): answered protocol {version!r}, which un does not speak")
    server.version, server.resources = version, _offers(result)
    _notify(run, server, "notifications/initialized")


def _stream(run: Run, server: Server) -> None:
    """Open `server`'s HTTP+SSE stream: a GET to its URL, held for the session, whose first event must announce a POST endpoint on the URL's origin, so the token goes nowhere else; `_listen` then hands each reply on it to the request awaiting it."""
    entry, listener = server.entry, Call()
    # Listed before the GET, so a run ending while it opens shuts it; every failure below takes it out again.
    server.calls.add(listener)
    try:
        try:
            response = _OPENER.open(_request(server, entry.url, {"Accept": "text/event-stream"}, held=listener.held), timeout=CONTACT_TIMEOUT)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise (_refused(server, exc.code) if exc.code in AUTH_REFUSED else McpError(f"{entry.name} ({entry.url}): HTTP {exc.code} to the event stream's GET")) from None
        except (OSError, http.client.HTTPException) as exc:
            raise _unanswered(entry, exc, CONTACT_TIMEOUT) from None
        try:
            kind, data = next(_events(response, entry, time.monotonic() + CONTACT_TIMEOUT), (None, ""))
            if kind != "endpoint":
                raise McpError(f"{entry.name} ({entry.url}): its event stream opened with no endpoint event")
            endpoint = urllib.parse.urljoin(entry.url, data.strip())
            if _origin(endpoint) != _origin(entry.url):
                raise McpError(f"{entry.name} ({entry.url}): its event stream names the endpoint {endpoint}, on another origin; refused")
            # http.client drops `fp` once a response with a Content-Length has been read whole.
            if response.fp is None:
                raise McpError(f"{entry.name} ({entry.url}): its event stream ended after its endpoint event")
            # The held stream waits for events with no timeout; the last socket recorded is the one the response reads.
            listener.held[-1].settimeout(None)
        except (OSError, http.client.HTTPException) as exc:
            response.close()
            raise _unanswered(entry, exc, CONTACT_TIMEOUT) from None
        except (McpError, ValueError):
            response.close()
            raise
    except Exception:
        server.calls.discard(listener)
        raise
    server.endpoint, server.stream = endpoint, response
    threading.Thread(target=_listen, args=(run, server, response, listener), name=f"mcp-{entry.name}-stream", daemon=True).start()


def _listen(run: Run, server: Server, response, listener: Call) -> None:
    """Hand each reply on `server`'s held stream to the request awaiting it, ignoring every other event, until the stream ends; then wake every request still waiting, and report the end."""
    # rat-tail: an ended stream is not reopened, so the server's tools fail until the next session; reconnecting is the upgrade.
    reason = "closed by the server"
    try:
        for _, data in _events(response, server.entry, float("inf")):
            try:
                message = json.loads(data)
            except (ValueError, RecursionError):
                continue
            if not isinstance(message, dict):
                continue
            if message.get("method") in LIST_CHANGED:
                server.refresh.set()
            elif "method" not in message and isinstance(ident := message.get("id"), int) and (slot := server.pending.get(ident)) is not None:
                slot[1] = message
                slot[0].set()
    except (OSError, ValueError, http.client.HTTPException, McpError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
    finally:
        response.close()
        server.calls.discard(listener)
        current = server.stream is response
        if current:
            server.stream = None
            for slot in tuple(server.pending.values()):
                slot[0].set()
    # A stream a discovery retry dropped is not this server's any more, and one a run's end shut is not a fault.
    if current and _alive(run):
        _fail(run, server, f"{server.entry.name} ({server.entry.url}): its event stream ended ({reason}); its tools fail until the next session")


def _connect(run: Run, server: Server) -> None:
    """Reach `server` on the newest era it speaks: `server/discover` at CURRENT, else, on a rejection or a discover result whose `supportedVersions` lacks CURRENT, the handshake, over the HTTP+SSE stream when the URL answered discover with 404 or 405 or `initialize` with any 4xx. A server that gave no answer is never taken for an older era; when its stream cannot be opened either, the `initialize` refusal is the error."""
    try:
        found = _send(run, server, DISCOVER, {}, timeout=CONTACT_TIMEOUT)
    except McpError as exc:
        if exc.status is None:
            raise
        if exc.status in MOVED:
            _stream(run, server)
    else:
        if not isinstance(versions := found.get("supportedVersions"), list) or CURRENT in versions:
            server.version, server.session_id, server.resources = CURRENT, None, _offers(found)
            return
    try:
        _handshake(run, server)
    except McpError as exc:
        if server.endpoint is not None or exc.status is None or not 400 <= exc.status < 500:
            raise
        try:
            _stream(run, server)
        except McpError:
            raise exc from None
        _handshake(run, server)


def _list(run: Run, server: Server) -> None:
    """Page `tools/list` and publish the listing whole."""
    tools, cursor = {}, None
    for _ in range(PAGES):
        result = _send(run, server, "tools/list", {"cursor": cursor} if cursor else {}, timeout=CONTACT_TIMEOUT)
        for item in result.get("tools", []):
            raw, un_name = item["name"], _tool_name(server.entry.name, item["name"])
            if un_name in server.resource_names.values():
                un_name = _digest_name(un_name, f"{server.entry.name}/tools/{raw}")
            if (held := tools.get(un_name)) is not None and held.raw != raw:
                _tell(run, f"{server.entry.name}: its tool {raw} derives the name {un_name}, which its tool {held.raw} has; {raw} is skipped")
                continue
            # rat-tail: only the plain token value is masked here, as in results; a value JSON-escaped inside the schema gets through.
            schema, renames = _schema(json.loads(_mask(server, json.dumps(item.get("inputSchema")))))
            tools[un_name] = Tool(raw, _mask(server, str(item.get("description") or "")), schema, renames)
        if not (cursor := result.get("nextCursor")):
            break
    server.tools = tools


def _attempt(run: Run, server: Server) -> bool | None:
    """One token read, contact and listing for `server`: None once it lists, else the failure reported naming the server, returning whether it was the token's."""
    if (stream := server.stream) is not None:
        server.stream = None
        stream.close()
    server.endpoint = server.version = server.session_id = None
    server.resources = False
    try:
        _token(run, server)
        _connect(run, server)
        _list(run, server)
    except McpError as exc:
        _fail(run, server, str(exc))
        return exc.token
    except MALFORMED as exc:
        _fail(run, server, f"{server.entry.name} ({server.entry.url}): discovery failed: {type(exc).__name__}: {exc}")
        return False
    if server.failure:
        run.session.note("mcp", f"{server.entry.name} answered; its tools join on the next prompt")
    server.failure = ""
    return None


def _token_files(server: Server) -> list:
    """Each token file looked for, with its modification time and size, or None where it is absent."""
    try:
        return [(path, (stat := path.stat()).st_mtime_ns, stat.st_size) if path.exists() else (path, None) for path in server.paths]
    except OSError:
        return [(path, None) for path in server.paths]


def _pause(run: Run, seconds: float) -> None:
    """Sleep `seconds`, waking every POLL to stop early once the run is over."""
    end = time.monotonic() + seconds
    while _alive(run) and (left := end - time.monotonic()) > 0:
        run.stop.wait(min(POLL, left))


def _close(server: Server) -> None:
    """Shut every connection `server` has in flight, its HTTP+SSE stream included."""
    # rat-tail: a worker blocked in a request when the module is dropped stops when that request ends, within CONTACT_TIMEOUT, because only SessionEnd shuts from outside; shutting from a /reload hook, which core does not offer to a dropped plugin, is the upgrade.
    # tuple() of a set of identity-hashed objects runs without releasing the GIL, so a concurrent add cannot break it.
    for call in tuple(server.calls):
        call.shut()


def _relist(run: Run, server: Server) -> None:
    """A refresh: page `tools/list` again on the held connection. A failure is reported once and keeps the last listing."""
    # rat-tail: a failed refresh leaves the last listing shown, so calls to those tools fail on their own; reconnecting on a refresh is the upgrade.
    try:
        _list(run, server)
    except McpError as exc:
        _fail(run, server, str(exc))
        return
    except MALFORMED as exc:
        _fail(run, server, f"{server.entry.name} ({server.entry.url}): refreshing its tools failed: {type(exc).__name__}: {exc}")
        return
    server.failure = ""


def _work(run: Run, server: Server) -> None:
    """One server's thread: discovery, setting `ready` after the first attempt and retried while the run lasts, after RETRY_FIRST s doubling to RETRY_CAP, or, for a token failure, once a token file changes, checked every RETRY_FIRST s; then a re-list each time `refresh` is set, until the run is over, when it shuts the server's connections."""
    try:
        delay, held = RETRY_FIRST, None
        while _alive(run):
            if held is None or _token_files(server) != held:
                failed = _attempt(run, server)
                server.ready.set()
                if failed is None:
                    break
                held = _token_files(server) if failed else None
            _pause(run, RETRY_FIRST if held is not None else delay)
            if held is None:
                delay = min(delay * 2, RETRY_CAP)
        server.live = True
        while _alive(run):
            if server.refresh.wait(POLL):
                server.refresh.clear()
                _relist(run, server)
                server.listed.set()
    finally:
        _close(server)


def _shown(un_name: str):
    """The schema `un_name` is shown with, read at each call; None, hiding it, once the run has ended, the server no longer lists the tool, or, for a resource tool, no longer offers resources."""
    def schema(_session):
        if (run := _RUN) is None:
            return None
        name, kind, _ = _OWNED[un_name]
        server = run.servers[name]
        if kind != "tool":
            return RESOURCE_SCHEMAS[kind] if server.resources else None
        current = server.tools.get(un_name)
        return None if current is None else current.schema

    return schema


def _decoded(data) -> bytes | None:
    """The bytes base64 `data` decodes to; None when it is not base64, which a provider would refuse."""
    try:
        return base64.b64decode(data, validate=True) if isinstance(data, str) else None
    except ValueError:
        return None


def _sniffed(raw: bytes) -> str | None:
    """Which of the four image types both provider adaptors send `raw` is by its signature, or None; restated from fs._media_type under ADR-0038, since a provider refuses a media_type the bytes disagree with and a server's mimeType is only a claim."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image_label(media) -> bool:
    """Whether a server labels content as any image type; the bytes, sniffed, decide which, so a non-standard label such as `image/jpg` still sends."""
    return isinstance(media, str) and media.lower().startswith("image/")


def _as_text(media, raw: bytes) -> str | None:
    """`raw` as UTF-8 text when `media` is a text-like type and the bytes decode, else None."""
    base = media.split(";")[0].strip().lower() if isinstance(media, str) else ""
    if not (base.startswith("text/") or base in TEXT_TYPES or base.endswith(("+json", "+xml"))):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _text(server: Server, text: str) -> dict:
    return {"type": "text", "text": _mask(server, text)}


def _media(kind: str, media: str, data: str) -> dict:
    return {"type": kind, "source": {"type": "base64", "media_type": media, "data": data}}


def _item(server: Server, item: dict) -> list[dict]:
    """One MCP content item as un blocks: text masked, an image or PDF as its block, a text-like blob as its decoded text, anything else as a text line naming it."""
    kind = item.get("type")
    if kind == "text":
        return [_text(server, str(item.get("text", "")))]
    if kind in ("image", "audio"):
        media, data = item.get("mimeType"), item.get("data")
        raw = _decoded(data)
        sniffed = None if raw is None else _sniffed(raw)
        if kind == "image" and _image_label(media) and sniffed is not None and len(data) <= IMAGE_LIMIT:
            return [_media("image", sniffed, data)]
        return [_text(server, f"[{kind}: {media}, {'?' if raw is None else len(raw)} bytes, not shown]")]
    if kind == "resource":
        resource = item.get("resource") if isinstance(item.get("resource"), dict) else {}
        if "text" in resource:
            return [_text(server, str(resource["text"]))]
        uri, media, blob = resource.get("uri"), resource.get("mimeType"), resource.get("blob")
        raw = _decoded(blob)
        if raw is not None and (decoded := _as_text(media, raw)) is not None:
            return [_text(server, decoded)]
        sent = None
        if raw is not None:
            sent = _sniffed(raw) if _image_label(media) and len(blob) <= IMAGE_LIMIT else PDF if media == PDF and raw.startswith(PDF_SIGNATURE) and len(blob) <= PDF_LIMIT else None
        if sent is None:
            return [_text(server, f"[resource: {uri}, {media}, {'?' if raw is None else len(raw)} bytes, not shown]")]
        return [_text(server, f"[resource: {uri}, {media}, {len(raw)} bytes]"), _media("document" if sent == PDF else "image", sent, blob)]
    if kind == "resource_link":
        return [_text(server, f"[resource link: {item.get('name')} {item.get('uri')} {item.get('mimeType')}]")]
    return [_text(server, f"[{kind} content, not shown]")]


def _returned(blocks: list[dict]) -> str | list[dict]:
    """All-text blocks as one joined string, as every tool before content blocks returned; otherwise the blocks, whose text core sends as one block ahead of every media block."""
    if all(block["type"] == "text" for block in blocks):
        return "\n".join(block["text"] for block in blocks)
    return blocks


def _content(server: Server, result: dict) -> str | list[dict]:
    """A `tools/call` result as the tool's text or blocks, masked; McpError carrying its masked text when the server flags it an error."""
    items = [item for item in result.get("content") or [] if isinstance(item, dict)]
    blocks = [block for item in items for block in _item(server, item)]
    if result.get("isError"):
        raise McpError(f"{server.entry.name}: " + "\n".join(block["text"] for block in blocks if block["type"] == "text"))
    if "structuredContent" in result and not any(item.get("type") == "text" for item in items):
        blocks.append(_text(server, json.dumps(result["structuredContent"], ensure_ascii=False)))
    return _returned(blocks)


def _offers(result: dict) -> bool:
    """Whether a discover or initialize result declares the `resources` capability."""
    return isinstance(caps := result.get("capabilities"), dict) and "resources" in caps


def _resource_name(server: Server, verb: str) -> str:
    """`<server>__<verb>`, or its digest form when the server's current listing has a tool of that un name."""
    name = _tool_name(server.entry.name, verb)
    if name in server.tools:
        return _digest_name(name, f"{server.entry.name}/resources/{verb}")
    return name


def _resource_list(run: Run, server: Server, call: Call, cursor) -> str:
    """One page of `server`'s resources, and on the first page every page of its resource templates, as masked JSON."""
    timeout = server.entry.timeout
    listed = _send(run, server, "resources/list", {"cursor": cursor} if isinstance(cursor, str) and cursor else {}, timeout=timeout, call=call)
    page = {"resources": listed.get("resources", [])}
    if not cursor:
        try:
            result = _send(run, server, "resources/templates/list", {}, timeout=timeout, call=call)
        except McpError as exc:
            if exc.code != NOT_FOUND:
                raise
        else:
            templates = list(result.get("resourceTemplates", []))
            for _ in range(PAGES - 1):
                if not (after := result.get("nextCursor")):
                    break
                result = _send(run, server, "resources/templates/list", {"cursor": after}, timeout=timeout, call=call)
                templates += result.get("resourceTemplates", [])
            page["resourceTemplates"] = templates
    if listed.get("nextCursor"):
        page["nextCursor"] = listed["nextCursor"]
    return _mask(server, json.dumps(page, ensure_ascii=False))


def _resource_read(run: Run, server: Server, call: Call, uri) -> str | list[dict]:
    if not isinstance(uri, str) or not uri:
        raise McpError(f"{server.entry.name}: read_resource takes a `uri` string")
    result = _send(run, server, "resources/read", {"uri": uri}, timeout=server.entry.timeout, call=call)
    return _returned([block for item in result.get("contents") or [] if isinstance(item, dict) for block in _item(server, {"type": "resource", "resource": item})])


def _invoke(un_name: str, kwargs: dict) -> str | list[dict]:
    if (run := _RUN) is None:
        raise McpError("the MCP session has ended")
    name, kind, raw = _OWNED[un_name]
    server, call = run.servers[name], Call()
    on_cancel(lambda: _cancel(run, server, call))
    if kind == "list":
        return _resource_list(run, server, call, kwargs.get("cursor"))
    if kind == "read":
        return _resource_read(run, server, call, kwargs.get("uri"))
    if (current := server.tools.get(un_name)) is None:
        raise McpError(f"{name} no longer offers {raw}")
    args = {current.renames.get(key, key): value for key, value in kwargs.items()}
    return _content(server, _send(run, server, "tools/call", {"name": raw, "arguments": args}, timeout=server.entry.timeout, call=call))


def _handler(un_name: str):
    # `**kwargs`, so core leaves argument checking to the server.
    def call(*, session, **kwargs):
        return _invoke(un_name, kwargs)

    return call


def _what(kind: str, raw: str) -> str:
    return f"tool {raw}" if kind == "tool" else f"{RESOURCE_VERBS[kind]} tool"


def _publish(run: Run) -> None:
    """Register every listed tool, and each resource-offering server's two resource tools, not yet registered, and give an already registered one its current listing's description; on the operator session's thread only. A name another server's tool, a drop-in or another plugin already holds is reported once and skipped."""
    # rat-tail: a re-listed tool's description is rewritten in the `un_meta` core attached at registration, since core re-registers only module-wide; a core call updating a registered tool's description is the upgrade.
    for server in run.servers.values():
        entry = server.entry
        offered = [(un_name, "tool", listed.raw, listed.description or listed.raw) for un_name, listed in server.tools.items()]
        # Only once an attempt has listed its tools, so the names below are derived against that listing: `failure` is "" after a listing and set while a retry runs.
        if server.resources and server.ready.is_set() and not server.failure:
            # Fixed at the first publish; a server tool listed later that derives one of them takes a digest name in `_list`.
            if not server.resource_names:
                server.resource_names = {kind: _resource_name(server, verb) for kind, verb in RESOURCE_VERBS.items()}
            offered += [(server.resource_names[kind], kind, "", RESOURCE_TEXT[kind]) for kind in RESOURCE_VERBS]
        for un_name, kind, raw, text in offered:
            owner = (entry.name, kind, raw)
            if (held := _OWNED.get(un_name)) is not None:
                if held != owner:
                    _tell(run, f"{entry.name}: its {_what(kind, raw)} derives the name {un_name}, which {held[0]}'s {_what(held[1], held[2])} has; it is skipped")
                else:
                    _REGISTERED[un_name].un_meta["description"] = f"[MCP {entry.name}] {text}"
                continue
            # Recorded before registering, since another thread's `_schemas` may read the schema as soon as it registers.
            _OWNED[un_name] = owner
            try:
                _REGISTERED[un_name] = tool(un_name, f"[MCP {entry.name}] {text}", _shown(un_name))(_handler(un_name))
            except ValueError as exc:
                del _OWNED[un_name]
                _tell(run, f"{entry.name}: its {_what(kind, raw)} is skipped: {exc}")


def _mine(session) -> bool:
    """Whether `session` is an operator's own, not a fork or a subagent, which reach the registered tools through the operator's `_RUN`."""
    return not (session.inherited or session.agent)


@hook("SessionStart")
def _start(session, **_):
    global _RUN
    if not SERVERS or not _mine(session) or (_RUN is not None and session is not _RUN.session):
        return
    if _RUN is None:
        _RUN = Run(session, {entry.name: Server(entry) for entry in SERVERS}, Path(session.root))
        for server in _RUN.servers.values():
            threading.Thread(target=_work, args=(_RUN, server), name=f"mcp-{server.entry.name}", daemon=True).start()
        # rat-tail: the first prompt waits up to START_WAIT so a prompt server's tools are on it; starting discovery at launch, before any prompt, would remove the wait.
        deadline = time.monotonic() + START_WAIT
        for server in _RUN.servers.values():
            server.ready.wait(max(0.0, deadline - time.monotonic()))
    _publish(_RUN)


@hook("UserPromptSubmit")
def _refresh(value, session, **_):
    # A server that finished discovery after SessionStart joins here; from the second prompt on, every listed server is re-listed first.
    if (run := _RUN) is None or session is not run.session:
        return
    if run.prompted:
        live = [server for server in run.servers.values() if server.live]
        for server in live:
            server.listed.clear()
            server.refresh.set()
        deadline = time.monotonic() + START_WAIT
        for server in live:
            server.listed.wait(max(0.0, deadline - time.monotonic()))
    run.prompted = True
    _publish(run)


@hook("SessionEnd")
def _end(session, **_):
    global _RUN
    if _RUN is not None and session is _RUN.session:
        run, _RUN = _RUN, None
        run.stop.set()
        for server in run.servers.values():
            _close(server)
