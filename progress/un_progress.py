"""Progress bars in the REPL. A source fires `Progress` with a key, done and total, and every live key is drawn in the `progress` cell. A polling thread fires `ProgressSource` when a source's watched files change, and each line a hook publishes under `progress` (the hooks plugin's `HookPublished`) becomes a `Progress` fire during the fire that ran it."""

from __future__ import annotations

import builtins
import glob
import itertools
import json
import os
import re
import signal
import socket
import string
import threading
import time
from pathlib import Path
from types import SimpleNamespace

# Run as `python -m un_progress` it is an out-of-process plugin speaking un's plugin protocol (`howto-plugin-protocol.md`), and `un` is not importable.
OUT_OF_PROCESS = __name__ == "__main__"
if not OUT_OF_PROCESS:
    from un import REGISTRY, Session, event, fire, hook, notice, service, use
else:
    # The names this module takes from `un`, each answered over the plugin channel by `_serve`.
    _SERVICES: dict = {}
    _HOOKS: dict = {}

    # Rebound by `_serve` once the channel is open.
    def _ASK(method: str, args: list, kwargs: dict | None = None):
        raise RuntimeError(f"progress asked un for {method} before its plugin channel was open")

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

    def fire(event: str, **kw) -> list:
        return _ASK("fire", [event], kw)

    def notice(text: str, *, fault: bool = True) -> None:
        _ASK("notice", [text], {"fault": fault})

    def use(namespace: str, name: str):
        # A missing service raises LookupError, from un's -32004, when it is called rather than here.
        return lambda *args, **kwargs: _ASK("use", [namespace, name, *args], kwargs)

UN_PLUGIN = {"description": "A progress bar in the REPL, fed by Progress fires and by hooks run under its helper"}

ADDED = {
    "Progress": "collect: returns ignored; one report from a source: key, done and total, optionally label, steps and end, or key and error. Added by the progress plugin",
    "ProgressStart": "collect: returns ignored; the first report of a key that is not already final, with key and report. Added by the progress plugin",
    "ProgressEnd": "collect: returns ignored; once, when a live key's done reaches its total or it reports end, with key and report. Added by the progress plugin",
    "ProgressSource": "collect: returns ignored; fired by the progress plugin's poller with reason discover, changed (with key and path) or recheck (with key). Added by the progress plugin",
}

# Before any @hook below, which refuses an undeclared event at decoration; out of process `_serve` declares them in its `initialize` answer.
if not OUT_OF_PROCESS:
    for _name, _text in ADDED.items():
        event(_name, _text)

CELL = ROLE = CLAIM = "progress"
TICK = 1.0
RECHECK = 30.0
DISCOVER_WAIT = 10.0
FIELDS = ("key", "done", "total", "label", "steps", "end", "error")

# Skin cell options and their defaults; a None style is the cell's `progress` role.
DEFAULTS = {"character_length": 20, "full": "█", "empty": "▒", "text": "{full}{percent}{empty} {step} {label}", "full_style": None, "empty_style": None, "text_style": None}
CHECKS = {
    "character_length": ("an integer of 1 or more", lambda v: type(v) is int and v >= 1),
    "full": ("a non-empty string", lambda v: isinstance(v, str) and v != ""),
    "empty": ("a non-empty string", lambda v: isinstance(v, str) and v != ""),
    "text": ("a string", lambda v: isinstance(v, str)),
    "full_style": ("a string", lambda v: isinstance(v, str)),
    "empty_style": ("a string", lambda v: isinstance(v, str)),
    "text_style": ("a string", lambda v: isinstance(v, str)),
}

_LOCK = threading.Lock()
_LIVE: dict[str, dict] = {}       # key -> last report; insertion order is start order
_FAILING: set[str] = set()        # keys, paths, globs and `option <name>`s reported and not yet good again
# `found` gathers discover lines while a discover fire runs, and is None otherwise.
_STATE: dict = {"session": None, "found": None, "thread": None, "sources": {}, "options": dict(DEFAULTS)}
_WANT = threading.Event()         # a discover fire is wanted on the next pass
_DISCOVERED = threading.Event()   # a wanted discover has finished
_STOP = threading.Event()         # the session is over


def _fail(session: Session | None, name: str, text: str) -> None:
    """Report `name` once, until it reports well again."""
    with _LOCK:
        if name in _FAILING:
            return
        _FAILING.add(name)
    session = session or _STATE["session"]
    if session is None:
        notice(f"un: progress: {name}: {text}")
    else:
        session.report("progress", f"{name}: {text}")


def _good(name: str) -> None:
    """`name` reports well again, so its next failure is reported."""
    with _LOCK:
        _FAILING.discard(name)


def _bad(key, report: dict) -> str | None:
    """Why a report cannot be drawn, or None."""
    if not isinstance(key, str) or not key:
        return "a report needs a non-empty string key"
    done, total = report.get("done"), report.get("total")
    # `type(...) is int` refuses True and False.
    if type(done) is not int or type(total) is not int or done < 0 or total < 1:
        return f"done and total must be integers with done >= 0 and total >= 1, not {done!r}/{total!r}"
    steps = report.get("steps")
    if steps is not None and not (isinstance(steps, list) and all(isinstance(s, str) for s in steps)):
        return "steps must be a list of strings"
    if not isinstance(report.get("label", ""), str):
        return "label must be a string"
    if not isinstance(report.get("end", False), bool):
        return "end must be true or false"
    return None


def _tile(glyph: str, n: int) -> str:
    return (glyph * (n // len(glyph) + 1))[:n]


def _segment(report: dict, options: dict) -> list[tuple[str, str | None]]:
    """One key's pieces: `text` filled, with `{full}` and `{empty}` sharing what the rest leaves of `character_length`. The caller holds _LOCK."""
    done, total = min(report["done"], report["total"]), report["total"]
    steps = report.get("steps") or []
    fields = {"percent": f"{100 * done // total}%", "step": steps[done] if done < len(steps) else "", "label": report.get("label", ""), "done": str(report["done"]), "total": str(total)}
    fmt = options["text"]
    if fmt == DEFAULTS["text"]:
        # The default drops an empty step or label with its space, so the segment ends at its last word.
        fmt = "{full}{percent}{empty}" + "".join(f" {{{name}}}" for name in ("step", "label") if fields[name])
    formatter, parts = string.Formatter(), []
    try:
        for literal, field, spec, conversion in formatter.parse(fmt):
            parts.append((literal, None))
            if field in ("full", "empty"):
                parts.append(("", field))
            elif field in fields:
                parts.append((formatter.format_field(formatter.convert_field(fields[field], conversion), spec), None))
            elif field is not None:
                parts.append(("{" + field + (f"!{conversion}" if conversion else "") + (f":{spec}" if spec else "") + "}", None))
    except ValueError:
        parts = [(fmt, None)]  # a malformed format is drawn as written
    cells = max(0, options["character_length"] - sum(len(text) for text, bar in parts if bar is None))
    full = cells * done // total
    counts = {"full": full, "empty": cells - full}
    pieces = [(_tile(options[bar], counts[bar]), options[f"{bar}_style"]) if bar else (text, options["text_style"]) for text, bar in parts]
    return [piece for piece in pieces if piece[0]]


def _publish(text: str | list) -> None:
    try:
        use("layout", "publish")(CELL, text, role=ROLE)
    except LookupError:
        pass  # the REPL plugin is disabled: nothing draws, and nothing is said


def _paint() -> None:
    """Publish every live key's pieces, or none to blank the cell; the caller holds _LOCK, so two threads cannot publish out of order."""
    options, pieces = _STATE["options"], []
    for report in _LIVE.values():
        if pieces:
            pieces.append(("  |  ", options["text_style"]))
        pieces += _segment(report, options)
    _publish(pieces)


def _take(session: Session | None, key, report: dict) -> None:
    if "error" in report:
        _fail(session, str(key), str(report["error"]))
        return
    if why := _bad(key, report):
        _fail(session, str(key or "progress"), why)
        return
    report = {name: report[name] for name in ("done", "total", "label", "steps", "end") if name in report}
    final = report.get("end") is True or report["done"] >= report["total"]
    with _LOCK:
        _FAILING.discard(key)
        new = key not in _LIVE
        if new and final:
            return  # already over when first seen, such as a finished build the lock still names
        if final:
            del _LIVE[key]
        else:
            _LIVE[key] = report
        _paint()
    # Outside _LOCK: markdown hooks on these run up to 120 s each.
    if new:
        fire("ProgressStart", session=session, key=key, report=report)
    if final:
        fire("ProgressEnd", session=session, key=key, report=report)


@hook("Progress")
def progress(session: Session | None = None, key=None, **report) -> None:
    """Take one report. Never raises into the thread that fired it."""
    try:
        _take(session or _STATE["session"], key, report)
    except Exception as exc:  # noqa: BLE001 - a broken bar must not fail the workflow that reported to it; it is reported instead
        _fail(session, "progress", f"{type(exc).__name__}: {exc}")


_KEY = f"Progress:{__name__}.{progress.__qualname__}"  # core.hook's registry key for the Progress hook


@hook("SessionStart")
def _hold(session: Session, **_) -> None:
    """Keep the operator's session to fire ProgressSource with, and start the poller once. A fork is held only until a main session starts."""
    # rat-tail: `un run` from a tty is not headless, so a plugin enabled there polls with no screen; a "REPL present" signal from the repl plugin is the upgrade.
    if session.headless:
        return
    with _LOCK:
        held = _STATE["session"]
        # SessionStart fires every turn with the same session, as a new view out of process; a detach() copy is not inherited and must not replace a held main.
        if held is not None and (held.id == session.id or session.inherited or not held.inherited):
            return
        _STATE["session"] = session
        thread = _STATE["thread"]
        if thread is None or not thread.is_alive():
            _WANT.set()
            _STATE["thread"] = threading.Thread(target=_poll, args=(progress,), name="progress-poll", daemon=True)
            _STATE["thread"].start()


@hook("SessionEnd")
def _ended(session: Session, **_) -> None:
    _STOP.set()


def _heard(session: Session | None = None, value=None, text: str = "", hook: str = "", **_) -> None:
    """Act on what a hook published under `progress`: each line is a report, or during the poller's discover fire a source's key and globs. A `publish: progress` hook fired again from within its own run, by a report this acts on, is refused by un's hook re-entry guard."""
    if value == CLAIM:
        _read(session or _STATE["session"], f"hook {hook}", text)


def _listen() -> None:
    """Claim `progress` and hear what hooks publish under it; with the hooks plugin disabled no hook can publish, so there are no sources and the bar takes direct Progress fires only."""
    try:
        use("hooks", "claim")(CLAIM)
    except LookupError:
        return
    # After the claim, so a disabled hooks plugin leaves no hook on its undeclared HookPublished.
    hook("HookPublished")(_heard)


if not OUT_OF_PROCESS:
    _listen()


def _poll(me) -> None:
    """The only thread that fires ProgressSource, until the session ends. In process it also exits once `me` is no longer the registered Progress hook, by identity, so a drop and re-import leaves one poller; out of process it runs until its process ends."""
    seen: dict[str, dict[str, int]] = {}
    fired: dict[str, float] = {}
    while (OUT_OF_PROCESS or REGISTRY["hook"].get(_KEY) is me) and not _STOP.is_set():
        try:
            _pass(seen, fired)
        except RuntimeError as exc:
            # /reload mutating REGISTRY under fire's unlocked iteration; the next pass retries.
            if "changed size during iteration" not in str(exc):
                _fail(None, "poll", f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - the bar keeps its last state and the next pass retries
            _fail(None, "poll", f"{type(exc).__name__}: {exc}")
        time.sleep(TICK)


def _pass(seen: dict, fired: dict) -> None:
    session = _STATE["session"]
    if _WANT.is_set():
        _WANT.clear()
        _STATE["found"] = {}
        fire("ProgressSource", session=session, reason="discover")
        # Rebound whole, so a reader on another thread sees one consistent dict.
        _STATE["sources"], _STATE["found"] = _STATE["found"], None
        # A discover asked for while this one ran waits for the next, which sees any hook registered since.
        if not _WANT.is_set():
            _DISCOVERED.set()
    sources = _STATE["sources"]
    for key in [key for key in seen if key not in sources]:
        del seen[key]
    now = time.monotonic()
    for key, globs in sources.items():
        stamps = _stamps(session, globs)
        before = seen.get(key, {})
        moved = [p for p, m in stamps.items() if before.get(p) != m] + [p for p in before if p not in stamps]
        seen[key] = stamps
        if moved:
            kw = {"reason": "changed", "path": moved[0]}
        elif key in _LIVE and now - fired.get(key, now) >= RECHECK:
            kw = {"reason": "recheck"}
        else:
            continue
        fired[key] = now
        fire("ProgressSource", session=session, key=key, **kw)


def _read(session: Session | None, source: str, text: str) -> None:
    """Act on each line one hook published; a line that does not parse is reported under `source` once, until that hook publishes cleanly."""
    # In process only the poller's own discover fire gathers sources, so a hook publishing on another thread meanwhile cannot add to them; out of process every broadcast arrives on a call's own thread, so any during that fire gathers.
    found = _STATE["found"] if OUT_OF_PROCESS or threading.current_thread() is _STATE["thread"] else None
    clean = True
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            clean = False
            _fail(session, source, f"a report line does not parse: {line[:80]!r}")
        elif found is not None and "watch" in row:
            if isinstance(row.get("key"), str) and isinstance(row["watch"], list) and all(isinstance(g, str) for g in row["watch"]):
                found.setdefault(row["key"], []).extend(row["watch"])
            else:
                clean = False
                _fail(session, source, f"a discover line needs a string key and a list of globs: {line[:80]!r}")
        else:
            fire("Progress", session=session, **{name: row[name] for name in FIELDS if name in row})
    if clean:
        _good(source)


def _stamps(session: Session, globs: list[str]) -> dict[str, int]:
    """Matched path -> mtime_ns for a source's globs, resolved against the project root."""
    root = Path(session.root).resolve()
    out: dict[str, int] = {}
    for pattern in globs:
        _readable(session, root, pattern)
        for name in glob.glob(pattern, root_dir=root, recursive=True):
            target = root / name
            try:
                out[str(target)] = target.stat().st_mtime_ns
            except FileNotFoundError:
                continue  # removed between the match and the stat
            except OSError as exc:
                _fail(session, str(target), exc.strerror or str(exc))
    return out


def _readable(session: Session, root: Path, pattern: str) -> None:
    """Report a glob whose fixed leading folder exists but cannot be listed, which glob reads as no match."""
    base = root
    for part in Path(pattern).parent.parts:
        if re.search(r"[*?[]", part):
            break
        base = base / part
    if base.is_dir() and not os.access(base, os.R_OK | os.X_OK):
        _fail(session, pattern, f"{base} cannot be read")
    else:
        _good(pattern)


@service("progress:discover")
def rediscover(root: Path) -> tuple[list[str], dict[str, str]]:
    """Ask the poller for its sources again; the source keys for /reload's line. Returns at once when no poller runs."""
    thread = _STATE["thread"]
    if thread is not None and thread.is_alive():
        _DISCOVERED.clear()
        _WANT.set()
        # rat-tail: a discover slower than DISCOVER_WAIT lists its keys on the next /reload; the sources are watched either way.
        _DISCOVERED.wait(DISCOVER_WAIT)
    return sorted(_STATE["sources"]), {}


@service("layout:progress")
def cell(**options) -> None:
    """Take the skin cell's options, each checked, and redraw; a bad or unknown option is reported once and keeps its default. Called bare, every default. Never raises."""
    # Checked outside _LOCK: _fail takes it, and it is not reentrant.
    chosen = dict(DEFAULTS)
    for name, value in options.items():
        if name not in CHECKS:
            _fail(None, f"option {name}", f"is not an option; the options are {', '.join(CHECKS)}")
        elif not CHECKS[name][1](value):
            _fail(None, f"option {name}", f"must be {CHECKS[name][0]}, not {value!r}; the default is drawn")
        else:
            chosen[name] = value
    with _LOCK:
        _STATE["options"] = chosen
        _paint()


# The protocol client (`_Record`, `_View`, `_error`, `_wire`, `_unwire`, `_serve`) follows howto-plugin-protocol.md; un ships no shared client, so each plugin carries its own.
class _Record(SimpleNamespace):
    """A record un sent, read by attribute, crossing back under its own `$type`."""


class _View(SimpleNamespace):
    """A session as un sent it: its fields by attribute, its `report` asked of un, crossing back as its id."""

    def report(self, source: str, text: str) -> None:
        _ASK("session.report", [self, source, text])


def _error(error: dict) -> Exception:
    """The exception for un's error reply to a request, as un would raise it in process."""
    message, data = error.get("message", ""), error.get("data") or {}
    if error.get("code") == -32004:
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
    """Serve un over the plugin channel until end-of-file: each of un's calls on a thread of its own, un's answers asked as requests naming the call they serve, and the process group ended at end-of-file, even while a call runs."""
    fd = int(os.environ["UN_PLUGIN_CHANNEL"])
    os.set_inheritable(fd, False)
    channel = socket.socket(fileno=fd)
    sending, waits, ids = threading.Lock(), {}, itertools.count(1)
    # The id of the un call this thread answers, which each request it sends names as its `cause`, so un serves the fires a hook makes inside that hook's call.
    answering = threading.local()

    def write(message: dict) -> None:
        with sending:
            channel.sendall(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    def ask(method: str, args: list, kwargs: dict | None = None):
        ident, slot = f"progress-{next(ids)}", [threading.Event(), None]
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
                _listen()
                write({"id": ident, "result": {"protocolVersion": 1, "description": UN_PLUGIN["description"],
                                               "events": [{"name": name, "description": text} for name, text in ADDED.items()],
                                               "hooks": [{"event": event, "name": name} for name, (event, _) in _HOOKS.items()],
                                               "services": [{"key": key, **({"description": fn.__doc__} if (fn.__doc__ or "").strip() else {})} for key, fn in _SERVICES.items()]}})
                return
            args, kwargs = _unwire(params.get("args", [])), _unwire(params.get("kwargs", {}))
            if message["method"] == "hook" and params.get("name") in _HOOKS:
                value = _HOOKS[params["name"]][1](**kwargs)
            elif message["method"] == "service" and params.get("key") in _SERVICES:
                value = _SERVICES[params["key"]](*args, **kwargs)
            else:
                raise LookupError(f"progress serves no {message['method']} {params.get('key') or params.get('name')!r}")
            write({"id": ident, "result": {"value": _wire(value)}})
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
