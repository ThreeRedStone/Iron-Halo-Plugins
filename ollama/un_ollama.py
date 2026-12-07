"""
Plugin-name: ollama

Ollama's native chat API. One registered provider per configured profile.

Serves every `[providers.<name>]` entry naming `adaptor = "ollama"`. un already reaches
ollama through `openai_provider`, so this file exists for the three things the OpenAI
compatibility shim cannot carry: a per-request context size (`options.num_ctx`), thinking in
both directions, and tool arguments as a JSON object rather than a string. Its shape follows
`openai_provider.py` function for function; the one divergence is that this does not stream,
because un's interactive surface discards text deltas anyway.

Writes: nothing. Network I/O only.
"""

from __future__ import annotations

import base64
import builtins
import dataclasses
import hashlib
import hmac
import io
import itertools
import json
import os
import secrets
import signal
import socket
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

# Run as `python -m un_ollama` it is an out-of-process plugin speaking un's plugin protocol (`howto-plugin-protocol.md`), and `un` is not importable.
OUT_OF_PROCESS = __name__ == "__main__"
if not OUT_OF_PROCESS:
    from un import (
        Profile,
        ProviderError,
        Reply,
        project_root,
        providers,
        service,
        wrap_output,
    )
else:
    # The names this module takes from `un`, each answered over the plugin channel by `_serve`.
    class ProviderError(Exception):
        """un's ProviderError, which crosses as error code -32005."""

    @dataclass(frozen=True)
    class Reply:
        content: list
        stop_reason: str
        usage: dict

    _SERVICES: dict = {}

    # Rebound by `_serve` once the channel is open.
    def _ASK(method: str, args: list, kwargs: dict | None = None):
        raise RuntimeError(f"ollama asked un for {method} before its plugin channel was open")

    def service(key: str):
        def declare(fn):
            _SERVICES[key] = fn
            return fn
        return declare

    def project_root():
        return _ASK("project_root", [])

    def providers(cwd):
        return _ASK("providers", [cwd])

    def wrap_output(text: str, token: str) -> str:
        return _ASK("wrap_output", [text, token])

    def notice(text: str, *, fault: bool = True) -> None:
        _ASK("notice", [text], {"fault": fault})

UN_PLUGIN = {"description": "Ollama's native /api/chat adaptor"}


class Unreachable(ProviderError):
    """Nothing answered at the profile's URL, or the endpoint refused the request."""


# un's five efforts against the three levels `think` takes. Both ends above `high` land on
# `high`, which is the most this API expresses - `openai_provider.EFFORT` makes the same
# collapse. Keyed exhaustively rather than defaulted: a sixth effort added to `core.EFFORTS`
# with no entry here raises KeyError, which is louder than sending the wrong level.
EFFORT = {"low": "low", "medium": "medium", "high": "high",
          "xhigh": "high", "max": "high"}

# `done_reason` to un's `stop_reason`. A reply carrying tool calls is `tool_use` whatever
# `done_reason` said, which `call` decides rather than this table.
STOP = {"stop": "end_turn", "length": "max_tokens"}

# Byte-identical to `openai_provider.NO_THINKING`, and matched narrowly for its reason: a
# looser match retries 400s that were never going to succeed. Observed from ollama 0.33.1 as
# `"granite3.3:8b" does not support thinking`.
NO_THINKING = "does not support thinking"

# rat-tail: one generous ceiling rather than a per-profile key. A cold load of a large local
# model takes minutes and no smaller number is defensible; the upgrade path is a `timeout`
# key on the profile if an operator ever needs a shorter one.
TIMEOUT = 600

# profile name -> the fallbacks that endpoint has already forced. `openai_provider`'s
# mechanism: one rejection buys the knowledge for the rest of the process.
_degraded: dict[str, set[str]] = {}

# Keys the wrap of a PDF's page text: the same token for the same text across a process, so prompt caching holds, and none a tool can compute.
_PAGE_KEY = secrets.token_bytes(16)
NO_TEXT_LAYER = "[this PDF has no text layer (likely scanned images), so no text could be sent in its place]"


def _emit(sink, channel: str, text: str) -> None:
    """Push to the caller's sink if there is one. Headless runs pass None."""
    if sink is not None:
        sink(channel, text)


def _warn(sink, text: str) -> None:
    """An operator-facing advisory, through the caller's sink where there is one.

    `note` rather than `error`: every caller reaches here having survived, and a failure raises
    `Unreachable` instead.
    """
    if sink is not None:
        sink("note", text)
        return
    if OUT_OF_PROCESS:
        # This process's stderr goes to its log; un prints the line to the operator's.
        notice(text, fault=False)
        return
    print(text, file=sys.stderr)


def _post(url: str, payload: dict, timeout: int = TIMEOUT) -> dict:
    """One JSON POST, one decoded JSON object back.

    `urlopen` raises `HTTPError` for a 4xx/5xx, which `call` reads for its body; every other
    failure to reach the endpoint is a `URLError` and is named here, because nothing above
    this can tell an operator more than that ollama is not answering at that URL.
    """
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError:
        # `HTTPError` SUBCLASSES `URLError`, so without this arm the handler below would
        # swallow every 4xx and 5xx as an unreachable endpoint, losing the status and the
        # body `call` reads its two fallbacks out of.
        raise
    except urllib.error.URLError as exc:
        raise Unreachable(f"no ollama endpoint answered at {url}: {exc.reason}") from exc


def _tools(tools: list[dict]) -> list[dict]:
    """un's tool schemas as ollama function definitions. One rename, one envelope."""
    return [{"type": "function",
             "function": {"name": tool["name"],
                          "description": tool["description"],
                          "parameters": tool["input_schema"]}}
            for tool in tools]


def _messages(system: str, messages: list[dict]) -> list[dict]:
    """un's canonical Anthropic-shaped messages as ollama messages.

    Three differences from the Messages API. The system prompt is a leading message.
    `thinking` has a field of its own in both directions, so it is carried rather than
    dropped the way `openai_provider` has to. And a tool RESULT is keyed by tool NAME where
    un carries a `tool_use_id`, so the name is recovered from a map built while walking the
    assistant turns that precede it.

    A result whose id names no call keeps its content and goes out unnamed. What the tool
    returned is what the model needs; keying it to whichever call came last would answer the
    wrong question, and dropping it would lose the answer without saying so.
    """
    out = [{"role": "system", "content": system}]
    named: dict[str, str] = {}
    for message in messages:
        role, content = message["role"], message["content"]
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        if role == "assistant":
            text = "".join(b["text"] for b in content if b["type"] == "text")
            thinking = "".join(b["thinking"] for b in content if b["type"] == "thinking")
            calls = []
            for block in content:
                if block["type"] == "tool_use":
                    named[block["id"]] = block["name"]
                    calls.append({"function": {"name": block["name"],
                                               "arguments": block["input"]}})
            built = {"role": role, "content": text}
            if thinking:
                built["thinking"] = thinking
            if calls:
                built["tool_calls"] = calls
            out.append(built)
            continue
        for block in content:
            if block["type"] == "tool_result":
                result = block["content"]
                built = {"role": "tool", "tool_name": named.get(block["tool_use_id"], "")}
                if isinstance(result, str):
                    built["content"] = result
                else:
                    # `content` is text alone; ollama carries a message's images as base64 beside it, a tool message's included, and has no field for a document, so a PDF goes as its page text.
                    pages = [_pdf_text(b) for b in result if b["type"] == "document"]
                    built["content"] = "\n".join([*(b["text"] for b in result if b["type"] == "text"), *_wrapped(pages)])
                    if images := [b["source"]["data"] for b in result if b["type"] == "image"]:
                        built["images"] = images
                out.append(built)
            elif block["type"] == "text":
                out.append({"role": role, "content": block["text"]})
    return out


def _pdf_text(block: dict) -> str:
    """A PDF document block as each page's text under `--- page <label> ---`; a sentence where there is no text to send.

    rat-tail: a copy of `openai_provider`'s extraction; one helper exported through `un` is the upgrade.
    """
    from pypdf import PdfReader

    # Broad: lenient parsing leaks builtin exceptions, and a raise here would fail every later request carrying this PDF.
    try:
        reader = PdfReader(io.BytesIO(base64.b64decode(block["source"]["data"])))
        pages = [(label, page.extract_text()) for label, page in zip(reader.page_labels, reader.pages, strict=True)]
    except Exception as exc:  # noqa: BLE001
        return f"[this PDF's text could not be extracted: {exc}]"
    if not any(text.strip() for _, text in pages):
        return NO_TEXT_LAYER
    return "\n".join(f"--- page {label} ---\n{text}" for label, text in pages)


def _wrapped(pages: list[str]) -> list[str]:
    """The PDFs' page texts as one wrap, since they are the tool's own output; none for none."""
    if not pages:
        return []
    extracted = "\n".join(pages)
    return [wrap_output(extracted, hmac.new(_PAGE_KEY, extracted.encode(), hashlib.sha256).hexdigest()[:16])]


def _content(message: dict) -> list[dict]:
    """One ollama reply message as un's content blocks.

    An empty text block is not appended: `Reply.text` would render it as a blank line on
    every tool-only turn. A call arriving with no `id` gets one synthesised from its name
    and position, because un pairs a result to its call by id and ollama does not promise
    one.
    """
    content: list[dict] = []
    if message.get("thinking"):
        content.append({"type": "thinking", "thinking": message["thinking"]})
    if message.get("content"):
        content.append({"type": "text", "text": message["content"]})
    for index, call in enumerate(message.get("tool_calls") or ()):
        function = call.get("function") or {}
        name = function.get("name", "")
        content.append({"type": "tool_use",
                        "id": call.get("id") or f"{name}-{index}",
                        "name": name,
                        # A JSON OBJECT on the wire, so no parse and no malformed-JSON
                        # failure mode. That is the fidelity this plugin exists for.
                        "input": function.get("arguments") or {}})
    return content


def _usage(data: dict) -> dict:
    """Ollama's counts as usage kinds: `prompt_eval_count` is `input` and `eval_count` is `output`.

    No cache kind is invented: ollama reports none, and a stated zero would claim a cache was consulted and missed.

    A counter that arrives as anything but a whole number is left out rather than counted. A turn that failed mid-generation can report `null`, and this reduction feeds a status line rendered every frame.
    """
    out = {}
    for wire, name in (("prompt_eval_count", "input"),
                       ("eval_count", "output")):
        value = data.get(wire)
        if isinstance(value, int) and not isinstance(value, bool):
            out[name] = value
    return out


def call(profile: Profile, *, system: str, messages: list[dict], tools: list[dict],
         model: str, effort: str, cache, emit=None) -> Reply:
    """One turn against one ollama endpoint.

    `cache` carries no instruction and that is not a gap: ollama places no cache breakpoints
    and reports no cache counters, so there is nothing to ask for and nothing to read back.
    """
    forced = _degraded.setdefault(profile.name, set())
    url = f"{profile.url.rstrip('/')}/api/chat"
    schemas = _tools(tools)
    # ollama reads `think` only at the top level, so a profile's `options.think` is lifted out and overrides the effort.
    options = {k: v for k, v in (profile.options or {}).items() if k != "think"}
    stated = "think" in (profile.options or {})
    think = profile.options["think"] if stated else EFFORT[effort] if effort else None
    source = "options.think" if stated else f"--effort {effort}"

    def issue() -> dict:
        payload = {"model": model, "messages": _messages(system, messages),
                   "stream": False}
        if options:
            payload["options"] = options
        # Omitted rather than sent empty, as `openai_provider` omits its own: some
        # OpenAI-compatible servers refuse `tools: []`, so an absent field and an empty one
        # are not the same request.
        if schemas:
            payload["tools"] = schemas
        if think is not None and "think" not in forced:
            payload["think"] = think
        return _post(url, payload)

    try:
        data = issue()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        if exc.code == 404:
            raise Unreachable(
                f"provider {profile.name!r} names model {model!r}, which that ollama does "
                f"not hold - run `ollama pull {model}`.") from exc
        # Matched on the body as well as the status, and taken at most once per profile. A
        # match on the status alone would retry 400s that were never going to succeed,
        # doubling every failing request.
        if exc.code == 400 and NO_THINKING in body and "think" not in forced:
            forced.add("think")
            # Said once per endpoint, not once per turn: the refusal is a property of the
            # model, and repeating it every turn is noise an operator learns to ignore.
            _warn(emit, f"warning: {model} does not accept thinking, so {source} is being dropped for provider {profile.name!r}.")
            data = issue()
        else:
            raise Unreachable(
                f"ollama at {url} refused the request ({exc.code}): {body}") from exc

    message = data.get("message") or {}
    content = _content(message)
    if message.get("content"):
        _emit(emit, "text", message["content"])
    calls = [block for block in content if block["type"] == "tool_use"]
    for block in calls:
        _emit(emit, "tool", block["name"])
    # A reply carrying calls stops FOR them whatever `done_reason` said: ollama reports
    # `stop` on a turn that called a tool, and keying off that alone would end the loop with
    # the call unanswered.
    stop = "tool_use" if calls else STOP.get(data.get("done_reason"), "end_turn")
    return Reply(content=content, stop_reason=stop, usage=_usage(data))


# rat-tail: five seconds. `/api/show` reads a manifest rather than loading a model, so it
# answers fast or the endpoint is not there - and this runs on a session's first turn, where
# `TIMEOUT`'s cold-load ceiling would stall the turn instead of the probe. The upgrade path
# is a `timeout` key on the profile if a hosted gateway ever needs longer.
PROBE_TIMEOUT = 5

# Ollama keys a model's window by ARCHITECTURE - `llama.context_length`,
# `qwen3.context_length` - and names the architecture in the same table, so the key is BUILT
# rather than searched for. A scan for the `.context_length` suffix reads whichever entry
# comes first on a multi-architecture manifest, which is a plausible implementation that is
# wrong on exactly the models most likely to need probing.
ARCHITECTURE = "general.architecture"


def _size(value: object) -> int | None:
    """A positive whole number, or None for anything else.

    `context._usable`'s rule, spelled here rather than imported: an aftermarket plugin
    reaching into a stock plugin's private helpers is a coupling neither side declares.
    `bool` is excluded explicitly because it is a subclass of `int`.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


@service("probe:ollama")
def probe(profile: Profile, model: str) -> int | None:
    """The window this profile will RUN with, or None when nothing here can state one.

    TWO numbers, and answering with the wrong one is why this does more than read a
    manifest. `/api/show` states what the model was trained to hold; `options.num_ctx`
    states what this profile asks ollama to allocate, and ollama allocates a default of its
    own when the profile asks for nothing. A session runs in the SMALLER of the two, so the
    smaller is what goes back - `context.window` takes this as a divisor, and a meter sized
    by the ceiling while ollama runs at its default reports a few percent full on a session
    that is already discarding its oldest turns.

    `/api/show`, not `/v1/models`. That path difference is the whole reason a probe belongs
    in a provider's own plugin: no OpenAI-compatible listing carries a context field at any
    endpoint, and the one that answers speaks ollama's vocabulary.

    A profile naming no `num_ctx` answers None rather than the ceiling, because the default
    is ollama's to choose and nothing here can read it - so un does not know this session's
    window, and `Meter.fullness` renders an unknown as an omitted field rather than as a
    number. The warning is what makes it knowable again, and it names `options.num_ctx`
    specifically: `context._gap` fires on the same None and sends the operator to a
    `[models."<model>"] context` entry, which fixes the METER and leaves the truncation.

    Registered at module level rather than inside `register`, because the key is per ADAPTOR
    where `provider:<name>` is per profile. A project with no ollama profile is unaffected -
    `context.launch` only asks for a probe under the adaptor its own profile names.

    What the endpoint could not be ASKED - it is down, or does not hold this model - raises
    instead, which is what `context.launch` reports.
    """
    info = _post(f"{profile.url.rstrip('/')}/api/show", {"model": model},
                 timeout=PROBE_TIMEOUT).get("model_info") or {}
    ceiling = _size(info.get(f"{info.get(ARCHITECTURE)}.context_length"))
    asked = _size((profile.options or {}).get("num_ctx"))
    # rat-tail: stderr, through `_warn`'s sinkless arm. A probe is handed a profile and a
    # model, so `Session.report`'s three sinks are out of reach from here; the upgrade path
    # is widening the probe contract to take the session, which is a core change to
    # `context.launch` for one message. Said once per session, since `launch` probes once.
    if asked is None:
        held = f", which holds {ceiling}" if ceiling else ""
        _warn(None, f"warning: provider {profile.name!r} states no options.num_ctx, so "
                    f"ollama runs {model} at its own default window and a long session "
                    f"drops its oldest turns with no error. Set options.num_ctx on that "
                    f"profile{held}.")
        return None
    if ceiling is not None and asked > ceiling:
        _warn(None, f"warning: provider {profile.name!r} asks for num_ctx = {asked}, above "
                    f"the {ceiling} {model} states as its context length; sizing this "
                    f"session's window to {ceiling}.")
        return ceiling
    return asked


def register(profiles) -> None:
    """Register one `provider:<name>` service per ollama-adaptor profile.

    No implicit default, as in `claude_subscription.register`: an aftermarket plugin claims
    only what the operator configured, or enabling it would change what an unrelated project
    talks to.
    """
    for profile in [p for p in profiles if p.adaptor == "ollama"]:
        def serve(*, system, messages, tools, model, effort, cache, emit=None,
                  _profile=profile):
            # `_profile` bound as a default rather than closed over: a closure would capture
            # the loop variable and leave every service serving the last profile.
            return call(_profile, system=system, messages=messages, tools=tools,
                        model=model, effort=effort, cache=cache, emit=emit)

        # Read by `core.variants("provider")` for `un --help`, so it names the endpoint
        # rather than repeating the adaptor for every row.
        serve.__doc__ = f"Ollama's native API at {profile.url}."
        service(f"provider:{profile.name}")(serve)


# The protocol client (`_Record`, `_error`, `_wire`, `_serve`) follows howto-plugin-protocol.md; un ships no shared client, so each plugin carries its own.
class _Record(SimpleNamespace):
    """A record un sent, read by attribute, crossing back under its own `$type`."""


def _error(error: dict) -> Exception:
    """The exception for un's error reply to a request, as un would raise it in process."""
    code, message, data = error.get("code"), error.get("message", ""), error.get("data") or {}
    if code == -32005:
        return ProviderError(message)
    if code == -32004:
        return LookupError(message)
    named = getattr(builtins, str(data.get("type", "")), None)
    return named(message) if isinstance(named, type) and issubclass(named, Exception) else RuntimeError(message)


def _wire(value):
    """`value` in the protocol's JSON forms."""
    if isinstance(value, Path):
        return {"$path": value.as_posix()}
    if isinstance(value, _Record):
        return {"$type": value._type, **{key: _wire(item) for key, item in vars(value).items() if key != "_type"}}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {"$type": type(value).__name__, **{field.name: _wire(getattr(value, field.name)) for field in dataclasses.fields(value)}}
    if isinstance(value, dict):
        # A plain dict's `$` key gains a `$`, so data never reads as a marker; the reader takes it off.
        return {f"${key}" if isinstance(key, str) and key.startswith("$") else key: _wire(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_wire(item) for item in value]
    return value


def _serve() -> None:
    """Serve un over the plugin channel until end-of-file: each of un's requests on a thread of its own, un's answers asked as requests, and the process group ended at end-of-file, even while a call runs."""
    fd = int(os.environ["UN_PLUGIN_CHANNEL"])
    os.set_inheritable(fd, False)
    channel = socket.socket(fileno=fd)
    sending, waits, ids = threading.Lock(), {}, itertools.count(1)
    # The sockets each running call opened, by un's id for the call, so un's `cancel` can shut an interrupted call's requests.
    calls, opened, cancelled, guard, connect = threading.local(), {}, set(), threading.Lock(), socket.create_connection

    def tracked(*args, **kwargs):
        sock = connect(*args, **kwargs)
        ident = getattr(calls, "ident", None)
        with guard:
            if ident in opened:
                opened[ident].append(sock)
            late = ident in cancelled
        if late:
            sock.shutdown(socket.SHUT_RDWR)
        return sock

    def cancel(ident) -> None:
        with guard:
            if ident not in opened:
                return
            cancelled.add(ident)
            shut = list(opened[ident])
        for sock in shut:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the call closed it already

    # rat-tail: a cancel reaches only sockets opened through socket.create_connection, as urllib opens its own; a call opening one otherwise runs to its end.
    socket.create_connection = tracked

    def write(message: dict) -> None:
        with sending:
            channel.sendall(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    def unwire(value, call):
        if isinstance(value, list):
            return [unwire(item, call) for item in value]
        if not isinstance(value, dict):
            return value
        if "$path" in value:
            return Path(value["$path"])
        if "$callback" in value:
            number = value["$callback"]
            return lambda *args: write({"method": "callback", "params": {"id": call, "callback": number, "args": _wire(list(args))}})
        if "$type" in value:
            return _Record(_type=value["$type"], **{key: unwire(item, call) for key, item in value.items() if key != "$type"})
        return {key[1:] if key.startswith("$$") else key: unwire(item, call) for key, item in value.items()}

    def ask(method: str, args: list, kwargs: dict | None = None):
        ident, slot = f"ollama-{next(ids)}", [threading.Event(), None]
        waits[ident] = slot
        params = {"args": _wire(args), "kwargs": _wire(kwargs or {})}
        # Asked while answering one of un's calls, it names that call, so un serves it in the call's context.
        if (cause := getattr(calls, "ident", None)) is not None:
            params["cause"] = cause
        write({"id": ident, "method": method, "params": params})
        slot[0].wait()
        if "error" in (reply := slot[1]):
            raise _error(reply["error"])
        return unwire(reply["result"]["value"], None)

    def declare() -> dict:
        register(providers(project_root() or Path.cwd()))
        return {"protocolVersion": 1, "description": UN_PLUGIN["description"],
                "services": [{"key": key, **({"description": fn.__doc__} if (fn.__doc__ or "").strip() else {})} for key, fn in _SERVICES.items()]}

    def answer(message: dict) -> None:
        ident = calls.ident = message["id"]
        try:
            respond(message)
        finally:
            with guard:
                opened.pop(ident, None)
                cancelled.discard(ident)

    def respond(message: dict) -> None:
        params, ident = message.get("params") or {}, message["id"]
        key = params.get("key", "")
        try:
            if message["method"] == "initialize":
                write({"id": ident, "result": declare()})
                return
            if message["method"] != "service" or key not in _SERVICES:
                raise LookupError(f"ollama serves no {message['method']} {key!r}")
            value = _SERVICES[key](*unwire(params.get("args", []), ident), **unwire(params.get("kwargs", {}), ident))
            write({"id": ident, "result": {"value": _wire(value)}})
        except ProviderError as exc:
            write({"id": ident, "error": {"code": -32005, "message": str(exc)}})
        except Exception as exc:  # noqa: BLE001 - every raise is the call's error reply, as un's own would be
            # Only a bare LookupError, un's own or this plugin's, is -32004; a KeyError keeps its name.
            if type(exc) is LookupError:
                write({"id": ident, "error": {"code": -32004, "message": str(exc)}})
            elif key.startswith("provider:"):
                # The text un's provider call gives any other raise in process (`core._fail_soft`).
                write({"id": ident, "error": {"code": -32005, "message": f"{type(exc).__name__}: {exc}"}})
            else:
                write({"id": ident, "error": {"code": -32000, "message": str(exc), "data": {"type": type(exc).__name__}}})

    globals()["_ASK"] = ask
    for line in channel.makefile("rb"):
        message = json.loads(line)
        if "method" not in message:
            if (slot := waits.pop(message.get("id"), None)) is not None:
                slot[1] = message
                slot[0].set()
        elif "id" in message:
            # Registered before the call's thread starts, so a cancel read right after it is not lost.
            with guard:
                opened[message["id"]] = []
            threading.Thread(target=answer, args=(message,), daemon=True).start()
        elif message["method"] == "cancel":
            cancel((message.get("params") or {}).get("id"))
    # End-of-file: un has ended, however it ended; a call still running ends with the group.
    os.killpg(0, signal.SIGKILL)


if OUT_OF_PROCESS:
    _serve()
else:
    # At import, against the project the process was launched in. Nothing is registered when
    # there is no table, which is what keeps a project that never configured one unchanged.
    register(providers(project_root() or Path.cwd()))
