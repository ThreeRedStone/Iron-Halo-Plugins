"""
Plugin-name: session_manager

A send-time rolling window over un's message list, for a model whose context is small.

Registers `history:rolling`. `history:` is the service KIND `core._sent` resolves a named filter
under, so it is fixed by un and not by this distribution's name. un sends the whole conversation
on every provider call; against an endpoint with no prompt cache and no error that is a session
which degrades silently, because the endpoint truncates its own oldest messages and the first
thing off the front is the user's original request. A session naming this filter decides what to
drop itself, and says so.

`session.messages` is never touched. What this returns is a PROJECTION applied on the way out,
so the transcript on disk, `core._check_prefix` and `/resume` all still describe the whole
conversation whatever one turn happened to send.

Knobs live in `[providers.<name>.options.rolling]` in `.un/config.toml`. `Profile.options` is the
free-form per-profile table core already declares and validates only as a dict, so this needs no
file and no core change - and it puts the knobs where the thing they describe is, since a context
window is a property of the endpoint and its model. A session or an agent selecting a small
provider gets that provider's budget; nothing else has to be said twice.

Writes: nothing. One probe read per (endpoint, model), through whatever `probe:` the session's
adaptor registers.
"""

from __future__ import annotations

import builtins
import dataclasses
import itertools
import json
import math
import os
import signal
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

# Run as `python -m un_session_manager` it is an out-of-process plugin speaking un's plugin protocol (`howto-plugin-protocol.md`), and `un` is not importable.
OUT_OF_PROCESS = __name__ == "__main__"
if not OUT_OF_PROCESS:
    from un import Profile, Session, hook, providers, service, use
else:
    # The names this module takes from `un`, each answered over the plugin channel by `_serve`.
    _SERVICES: dict = {}
    _HOOKS: dict = {}

    # Rebound by `_serve` once the channel is open.
    def _ASK(method: str, args: list, kwargs: dict | None = None):
        raise RuntimeError(f"un-session-manager asked un for {method} before its plugin channel was open")

    def hook(event: str):
        def declare(fn):
            _HOOKS[fn.__name__] = (event, fn)
            return fn
        return declare

    def service(key: str):
        def declare(fn):
            _SERVICES[key] = fn
            return fn
        return declare

    def providers(cwd):
        return _ASK("providers", [cwd])

    def use(namespace: str, name: str):
        # Raised at the lookup, as un's `use` raises, so `_window` tells no probe from a probe that raised.
        if name not in _ASK("variants", [namespace]):
            raise LookupError(f"no {namespace} {name!r}")
        return lambda *args, **kwargs: _ASK("use", [namespace, name, *args], kwargs)

UN_PLUGIN = {"description": "A send-time rolling window over the message list"}

# The sub-table of `[providers.<name>.options]` this filter reads. Namespaced by the filter's own
# name rather than sitting flat in `options`, because that table is shared with whatever the
# adaptor reads out of it - and a `budget` key meaning two things is how one of them gets lost.
OPTIONS_KEY = "rolling"

# The `[rolling]` keys and what they mean when the profile states none.
#
# `chars_per_token` is deliberately below the ~4 characters English averages: the estimate has
# to be conservative, and a LOW divisor overestimates what is kept. The failure mode of an
# over-tight estimate is dropping more than necessary, which the model can work around; an
# over-loose one is the silent truncation this plugin exists to prevent.
#
# `reserve` is what the reply needs, which is why a budget is not a window: the model has to fit
# its answer inside the same context the prompt was measured against.
#
# `keep_spans` is a FLOOR rather than a target: it is what comes back when the budget cannot
# hold even one exchange. A model told only that its own last turn was dropped cannot act.
DEFAULTS = {"budget": 0, "reserve": 2048, "chars_per_token": 3.0, "keep_spans": 1}

# What stands where the dropped exchanges were. Named rather than silent: a send that presents
# the gap as though it never existed lets the model reason from a conversation it believes is
# complete, which is what would make this filter worse than the truncation it replaces.
MARKER = ("[un: {n} earlier exchanges were dropped from this message list so the conversation "
          "fits the model's context window. The transcript on disk still holds them.]")

# (endpoint url, model) -> the window that probe answered, or None for an adaptor registering
# none. `un_ollama._degraded`'s arrangement: one reading buys the knowledge for the rest of the
# process. Keyed on the PAIR rather than on the session, so a subagent on the same endpoint
# reuses it - `context.launch` already probes once per session, and this is the second consumer
# the probe contract now has.
_windows: dict[tuple[str, str], int | None] = {}

# Session ids already told that nothing here can size a budget. Per SESSION rather than per
# process: a filter is resolved on every provider call, once per turn and again for every tool
# round-trip inside one, so an unguarded report would bury the operator's own output - while a
# process-wide flag would leave every session after the first with no explanation at all.
_said: set[str] = set()


def _profile(session: Session) -> Profile | None:
    """The profile serving this session, or None when nothing configured claims its name.

    Re-read per call rather than cached, which is what `providers` itself does and for its
    stated reason: `tomllib` on a file this size costs nothing next to one round trip.
    """
    return next((p for p in providers(session.root) if p.name == session.provider), None)


def _entry(profile: Profile | None) -> dict:
    """The `[providers.<name>.options.rolling]` table, or nothing when the profile states none.

    Guarded on shape, because core validates `options` as a dict and never looks inside it - the
    vocabulary is the reader's, so a typo arrives on the TURN path where raising would end a
    session mid-conversation.
    """
    if profile is None:
        return {}
    entry = profile.options.get(OPTIONS_KEY)
    return entry if isinstance(entry, dict) else {}


def _number(value: object, default: float) -> float:
    """A positive number, or the default for anything else.

    `context._clean`'s rule, spelled here rather than imported for `un_ollama._size`'s reason: an
    aftermarket plugin reaching into a stock plugin's private helpers is a coupling neither side
    declares. `bool` is excluded explicitly because it is a subclass of `int`, so `budget = true`
    would otherwise be a budget of one token.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return default
    return value


def _knobs(profile: Profile | None) -> dict:
    """Every key, each falling back on its own.

    FIELD-WISE, never entry-wide, which is `context._clean`'s rule: one mistyped value must not
    discard the three an operator got right.
    """
    entry = _entry(profile)
    return {key: _number(entry.get(key), default) for key, default in DEFAULTS.items()}


def _text(message: dict) -> str:
    """Every character of a message that will reach the model, whatever block it hides in.

    Exhaustive over un's canonical shape rather than over the block types this author happened
    to remember. A type the walk misses costs nothing visible - it just makes the estimate
    quietly too low, which is the direction that truncates.

    A bare `str` content is not an edge case: `run_agent` appends the user's prompt that way,
    so a walk handling only block lists misses every prompt in the conversation.
    """
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    out = []
    for block in content:
        if not isinstance(block, dict):
            out.append(str(block))
            continue
        kind = block.get("type")
        if kind == "text":
            out.append(str(block.get("text", "")))
        elif kind == "thinking":
            out.append(str(block.get("thinking", "")))
        elif kind == "tool_use":
            # The NAME as well as the input: a tool call costs the model both, and the name is
            # the half a walk reading only `input` leaves out.
            out.append(str(block.get("name", "")))
            out.append(json.dumps(block.get("input", {}), default=str))
        elif kind == "tool_result":
            inner = block.get("content")
            out.append(inner if isinstance(inner, str) else json.dumps(inner, default=str))
    return "".join(out)


def estimate(messages: list[dict], chars_per_token: float) -> int:
    """Roughly how many tokens this list costs. Conservative by construction.

    un holds no tokenizer and `prompt_eval_count` arrives WITH the reply, so a filter deciding
    before the call decides on an estimate. Characters over a fixed ratio, rounded up.

    Deliberately not a tokenizer. An exact count would mean a dependency and a model download
    for a number whose only job is to sit on the correct side of a comparison, and the ratio is
    a config key precisely because an operator who measures their own content can do better than
    any default.
    """
    return math.ceil(sum(len(_text(message)) for message in messages) / chars_per_token)


def _window(session: Session, profile: Profile | None) -> int | None:
    """What this session's endpoint says its model runs in, asked once per (url, model)."""
    if profile is None:
        return None
    key = (profile.url, session.model)
    if key in _windows:
        return _windows[key]
    try:
        probe = use("probe", profile.adaptor)
    except LookupError:
        # This adaptor registers no probe, as the stock openai one does not: its endpoint reports no window. An ordinary case, not a failure, and `context.launch` treats the same absence the same way.
        _windows[key] = None
        return None
    try:
        answer = probe(profile, session.model)
    except Exception as exc:  # noqa: BLE001
        # Whatever third-party code raises against a third-party endpoint. The turn has to go
        # out however the probe went, so this degrades to "no budget" rather than ending a run.
        session.report("rolling: probe",
                       f"could not read a context window for {session.model!r}: {exc}")
        answer = None
    usable = answer if isinstance(answer, int) and not isinstance(answer, bool) \
        and answer > 0 else None
    _windows[key] = usable
    return usable


def _budget(session: Session, profile: Profile | None, knobs: dict) -> int | None:
    """How many tokens this send may spend, or None when nothing here can state a number.

    A stated `budget` wins outright and is asked for no probe: a number an operator typed is a
    decision, and deleting it is how they defer to the endpoint. Otherwise the endpoint's own
    window, less what the reply needs.
    """
    if knobs["budget"]:
        return int(knobs["budget"])
    window = _window(session, profile)
    if window is None:
        return None
    return max(int(window - knobs["reserve"]), 0)


def _say_once(session: Session) -> None:
    """Tell the operator this session is going out whole, one time.

    Named rather than guessed: a filter that cannot size a budget has no basis for any cut, and
    a guess on a window nobody stated is how a session ends up dropping the turns it needed.
    """
    if session.id in _said:
        return
    _said.add(session.id)
    session.report(
        "rolling",
        f"no budget for {session.model!r}: set budget under "
        f"[providers.{session.provider}.options.{OPTIONS_KEY}], or use a provider whose adaptor "
        "registers a probe. This conversation is being sent whole.")


def _spans(messages: list[dict]) -> tuple[list[dict], list[list[dict]]]:
    """The list as a head plus one span per assistant message.

    A span is one assistant message together with everything up to the NEXT assistant message.
    The head is whatever precedes the first assistant message, which is the original request.

    That is the only unit a cut can land between. The `tool_result` blocks answering an
    assistant's `tool_use` blocks live in the message after it, so cutting by message orphans a
    call - which Anthropic refuses outright and which `transcript._close` already exists to
    prevent on the restore path. Operator `system` text is positionally constrained the same way:
    it must be last or be followed by an assistant turn, the reason `core._interrupted` states.
    Keeping whole spans satisfies both without either needing a rule of its own.
    """
    head: list[dict] = []
    spans: list[list[dict]] = []
    for message in messages:
        if message.get("role") == "assistant":
            spans.append([message])
        elif spans:
            spans[-1].append(message)
        else:
            head.append(message)
    return head, spans


def _marker(dropped: int) -> dict:
    """What stands where the dropped spans were.

    `core._interrupted`'s shape, and for its stated reason: un has already needed to say
    something to the model that is neither the user nor the assistant, and a `role: "system"`
    message is not available for it - such a message must be last or be followed by an assistant
    turn, and the next prompt lands behind this one, so a system marker is legal when written and
    illegal one turn later.

    A BLOCK LIST rather than a bare string, matching that precedent exactly: `run_agent` derives
    `turn_index` by counting user messages whose content is a `str`, and while this list is not
    what gets counted, the trap costs nothing to remove for anyone who later points this helper
    at `session.messages`.
    """
    return {"role": "user", "content": [{"type": "text", "text": MARKER.format(n=dropped)}]}


@hook("SessionStart")
def select(*, session: Session) -> None:
    """Let `[providers.<name>].options.history` name this session's filter.

    `core._sent` reads `session.history` and nothing else, and no provider key supplies it, so a
    profile selecting a filter happens HERE: once, before the first provider call, with no core
    change. That is the same reason `_entry` reads the knobs out of `options` - core validates
    that table as a dict and never looks inside, which is what leaves the vocabulary to whichever
    plugin owns it.

    Contributes no prompt text. `SessionStart` collects returned strings into the system prompt,
    so this returns None: what it has to say it says by setting a field.

    A session arriving with `history` already set keeps it. That is `--history` or an agent's
    `history:` frontmatter having spoken, and a profile must overrule neither - which preserves
    the precedence `model` and `effort` already follow.
    """
    if session.history:
        return
    profile = _profile(session)
    if profile is None:
        return
    named = profile.options.get("history")
    # Guarded on shape for `_entry`'s reason, and ignored rather than raised on: this runs at
    # session start, where a raise ends the run over a typo, and `use` already names what the
    # namespace holds when the filter turns out not to exist.
    if isinstance(named, str) and named:
        session.history = named


@service("history:rolling")
def rolling(session: Session) -> list[dict]:
    """The newest exchanges that fit, behind the original request, with the gap marked.

    Returns `session.messages` ITSELF rather than a copy whenever nothing needs dropping, so a
    session naming this filter pays what an unfiltered one pays.
    """
    profile = _profile(session)
    knobs = _knobs(profile)
    budget = _budget(session, profile, knobs)
    if budget is None:
        _say_once(session)
        return session.messages
    ratio = knobs["chars_per_token"]
    if estimate(session.messages, ratio) <= budget:
        return session.messages

    head, spans = _spans(session.messages)
    # At least one, whatever the file says. `_number` only refuses a value that is not a positive
    # number, so a fractional `keep_spans = 0.5` survives it and truncates to a floor of zero -
    # which would send the request and the marker and no conversation at all, against a README
    # that promises the newest exchange always comes back.
    floor = max(int(knobs["keep_spans"]), 1)
    # The marker is charged at the widest count it could carry, before knowing how many spans
    # will go. Conservative in the right direction: it can only make the estimate too high,
    # which drops one more exchange than strictly necessary rather than overrunning the window.
    spent = estimate(head, ratio) + estimate([_marker(len(spans))], ratio)
    keep: list[list[dict]] = []
    for span in reversed(spans):
        cost = estimate(span, ratio)
        # The floor is tested BEFORE the budget, which is what makes it a floor: under it, a span
        # is taken whatever it costs.
        if len(keep) >= floor and spent + cost > budget:
            break
        keep.append(span)
        spent += cost
    keep.reverse()

    dropped = len(spans) - len(keep)
    if not dropped:
        # A floor above the number of spans present, or a budget that turned out to hold them
        # all. Nothing went, so there is nothing to mark and no reason to have built a new list.
        return session.messages
    return head + [_marker(dropped)] + [message for span in keep for message in span]


# The protocol client (`_Record`, `_View`, `_error`, `_wire`, `_unwire`, `_serve`) follows howto-plugin-protocol.md; un ships no shared client, so each plugin carries its own.
class _Record(SimpleNamespace):
    """A record un sent, such as a `Profile`, read by attribute, crossing back under its own `$type`."""


class _View(SimpleNamespace):
    """A session as un sent it: its fields by attribute, its messages and `report` asked of un, crossing back as its id."""

    @property
    def messages(self) -> list[dict]:
        if "_messages" not in vars(self):
            got, start = [], 0
            while start is not None:
                page = _ASK("session.messages", [self, start])
                got, start = got + page["messages"], page["next"]
            self._messages = got
        return self._messages

    def report(self, source: str, text: str) -> None:
        _ASK("session.report", [self, source, text])


def _error(error: dict) -> Exception:
    """The exception for un's error reply to a request, as un would raise it in process."""
    code, message, data = error.get("code"), error.get("message", ""), error.get("data") or {}
    if code == -32005:
        return type(str(data.get("type") or "ProviderError"), (Exception,), {})(message)
    if code == -32004:
        return LookupError(message)
    named = getattr(builtins, str(data.get("type", "")), None)
    return named(message) if isinstance(named, type) and issubclass(named, Exception) else RuntimeError(message)


def _wire(value):
    """`value` in the protocol's JSON forms."""
    if isinstance(value, Path):
        return {"$path": value.as_posix()}
    if isinstance(value, _View):
        return {"$session": value.id}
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


def _unwire(value):
    """`value` from the protocol's JSON forms."""
    if isinstance(value, list):
        return [_unwire(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "$path" in value:
        return Path(value["$path"])
    if "$session" in value:
        return _View(**{**{key: _unwire(item) for key, item in value.items() if key != "$session"}, "id": value["$session"]})
    if "$type" in value:
        return _Record(_type=value["$type"], **{key: _unwire(item) for key, item in value.items() if key != "$type"})
    return {key[1:] if key.startswith("$$") else key: _unwire(item) for key, item in value.items()}


def _serve() -> None:
    """Serve un over the plugin channel until end-of-file: each of un's requests on a thread of its own, un's answers asked as requests, a session's changed `history` returned with the call, and the process group ended at end-of-file, even while a call runs."""
    fd = int(os.environ["UN_PLUGIN_CHANNEL"])
    os.set_inheritable(fd, False)
    channel = socket.socket(fileno=fd)
    sending, waits, ids = threading.Lock(), {}, itertools.count(1)
    # The id of the un call this thread answers, which each request it sends names as its `cause`.
    answering = threading.local()

    def write(message: dict) -> None:
        with sending:
            channel.sendall(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    def ask(method: str, args: list, kwargs: dict | None = None):
        ident, slot = f"un-session-manager-{next(ids)}", [threading.Event(), None]
        waits[ident] = slot
        params = {"args": _wire(args), "kwargs": _wire(kwargs or {})}
        if (cause := getattr(answering, "cause", None)) is not None:
            params["cause"] = cause
        write({"id": ident, "method": method, "params": params})
        slot[0].wait()
        if "error" in (reply := slot[1]):
            raise _error(reply["error"])
        return _unwire(reply["result"]["value"])

    def answer(message: dict) -> None:
        params, ident = message.get("params") or {}, message["id"]
        answering.cause = ident
        try:
            if message["method"] == "initialize":
                write({"id": ident, "result": {"protocolVersion": 1, "description": UN_PLUGIN["description"],
                                               "hooks": [{"event": event, "name": name} for name, (event, _) in _HOOKS.items()],
                                               "services": [{"key": key, **({"description": fn.__doc__} if (fn.__doc__ or "").strip() else {})} for key, fn in _SERVICES.items()]}})
                return
            args, kwargs = _unwire(params.get("args", [])), _unwire(params.get("kwargs", {}))
            views = [item for item in (*args, *kwargs.values()) if isinstance(item, _View)]
            before = [(view.approval, view.history) for view in views]
            if message["method"] == "hook" and params.get("name") in _HOOKS:
                value = _HOOKS[params["name"]][1](**kwargs)
            elif message["method"] == "service" and params.get("key") in _SERVICES:
                value = _SERVICES[params["key"]](*args, **kwargs)
            else:
                raise LookupError(f"un-session-manager serves no {message['method']} {params.get('key') or params.get('name')!r}")
            result = {"value": _wire(value)}
            # un sets the two fields a call may change on the session it sent, as `select` sets `history` in process.
            if views and (changed := {key: getattr(views[0], key) for key, was in zip(("approval", "history"), before[0], strict=True) if getattr(views[0], key) != was}):
                result["session"] = changed
            write({"id": ident, "result": result})
        except Exception as exc:  # noqa: BLE001 - every raise is the call's error reply, as un's own would be
            # Only a bare LookupError, un's own or this plugin's, is -32004; a KeyError keeps its name.
            if type(exc) is LookupError:
                write({"id": ident, "error": {"code": -32004, "message": str(exc)}})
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
            threading.Thread(target=answer, args=(message,), daemon=True).start()
    # End-of-file: un has ended, however it ended; a call still running ends with the group.
    os.killpg(0, signal.SIGKILL)


if OUT_OF_PROCESS:
    _serve()
