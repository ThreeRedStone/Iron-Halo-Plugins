"""
Plugin-name: claude_usage

The Claude subscription's weekly usage in the REPL's `claude_usage` cell: a bar, the percent used, and the day the week's limit runs out at the average rate so far, or the reset day when that comes first. At session start and each turn it compares the host clock with the last check saved in `.un/claude_usage.json`; once `INTERVAL_HOURS` have passed it asks `/api/oauth/usage` on a background thread with the `claude_subscription` plugin's OAuth token and saves the answer. Between fetches the saved answer is drawn."""

from __future__ import annotations

import builtins
import dataclasses
import itertools
import json
import os
import signal
import socket
import string
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

# Run as `python -m un_claude_usage` it is an out-of-process plugin speaking un's plugin protocol (`howto-plugin-protocol.md`), and `un` is not importable.
OUT_OF_PROCESS = __name__ == "__main__"
if not OUT_OF_PROCESS:
    from un import Session, hook, notice, service, use
else:
    # The names this module takes from `un`, each answered over the plugin channel by `_serve`.
    _SERVICES: dict = {}
    _HOOKS: dict = {}

    # Rebound by `_serve` once the channel is open.
    def _ASK(method: str, args: list, kwargs: dict | None = None):
        raise RuntimeError(f"claude_usage asked un for {method} before its plugin channel was open")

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

    def notice(text: str, *, fault: bool = True) -> None:
        _ASK("notice", [text], {"fault": fault})

    def use(namespace: str, name: str):
        return lambda *args, **kwargs: _ASK("use", [namespace, name, *args], kwargs)

UN_PLUGIN = {"description": "The Claude subscription's weekly usage and projected lockout day in a REPL cell, fetched at most every few hours"}

# rat-tail: a constant, since a top-level config table is refused by the cli's key check; a `[providers.<name>] options` key on the subscription profile is the upgrade.
INTERVAL_HOURS = 2.0
URL = "https://api.anthropic.com/api/oauth/usage"
BETA = "oauth-2025-04-20"
TIMEOUT = 30
WEEK = timedelta(days=7)
CELL = "claude_usage"
STATE = Path(".un/claude_usage.json")

# Skin cell options and their defaults; a None style is the cell's own.
DEFAULTS = {"character_length": 20, "full": "█", "empty": "▒", "text": "{full}{empty} {percent} {out}", "full_style": None, "empty_style": None, "text_style": None}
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
_STATE: dict = {"running": False, "tried": False, "failing": None, "options": dict(DEFAULTS), "root": None}


def _report(session: Session | None, text: str) -> None:
    """Report a failure once, until a fetch succeeds."""
    with _LOCK:
        if _STATE["failing"] == text:
            return
        _STATE["failing"] = text
    if session is None:
        notice(f"un: claude_usage: {text}")
    else:
        session.report("claude_usage", text)


def _load(root: Path) -> dict:
    try:
        saved = json.loads((root / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _save(root: Path, saved: dict) -> None:
    path = root / STATE
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(saved), encoding="utf-8")
    temp.replace(path)


def _weekly(answer: dict) -> dict:
    """The `weekly_all` limit as {percent, resets_at}; raises ValueError naming what is missing."""
    for limit in answer.get("limits") or []:
        if isinstance(limit, dict) and limit.get("kind") == "weekly_all":
            percent = limit.get("percent")
            if not isinstance(percent, (int, float)) or isinstance(percent, bool):
                raise ValueError(f"weekly_all percent is {percent!r}, not a number")
            return {"percent": round(percent), "resets_at": limit.get("resets_at") or ""}
    raise ValueError("the answer has no weekly_all limit")


def _fetch(root: Path) -> dict:
    issuer = use("oauth", "anthropic")()
    bearer = use("credential", "token")(issuer, root)
    headers = {"Authorization": f"Bearer {bearer}", "anthropic-beta": BETA, "Accept": "application/json"}
    # Cloudflare refuses urllib's default user-agent, so the subscription client's own is sent.
    if issuer.user_agent:
        headers["User-Agent"] = issuer.user_agent
    request = urllib.request.Request(URL, headers=headers)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read())


def lockout(percent: int, measured_at: float, resets_at: str) -> datetime | None:
    """When usage reaches 100% if it keeps the week's average rate up to `measured_at`, held at the reset when it would come later or nothing is used yet; None when the limit is already spent or there is no measurement."""
    try:
        reset = datetime.fromisoformat(resets_at)
    except (TypeError, ValueError):
        return None
    measured = datetime.fromtimestamp(measured_at, reset.tzinfo)
    elapsed = measured - (reset - WEEK)
    if percent >= 100 or elapsed <= timedelta(0):
        return None
    if percent <= 0:
        return reset
    return min(measured + elapsed * (100 - percent) / percent, reset)


def _pieces(saved: dict, options: dict) -> list[tuple[str, str | None]]:
    """The cell's pieces: `text` filled in, with `{full}` and `{empty}` sharing what the rest leaves of `character_length`."""
    percent = min(max(int(saved["percent"]), 0), 100)
    out = lockout(percent, saved.get("measured_at", 0), saved.get("resets_at", ""))
    try:
        reset = datetime.fromisoformat(saved.get("resets_at", "")).astimezone().strftime("%a")
    except (TypeError, ValueError):
        reset = ""
    fields = {"percent": f"{percent}%", "out": out.astimezone().strftime("%a") if out else "", "reset": reset}
    parts = []
    try:
        for literal, field, _, _ in string.Formatter().parse(options["text"]):
            parts.append((literal, None))
            if field in ("full", "empty"):
                parts.append(("", field))
            elif field in fields:
                parts.append((fields[field], None))
            elif field is not None:
                parts.append(("{" + field + "}", None))
    except ValueError:
        parts = [(options["text"], None)]  # a malformed format is drawn as written
    cells = max(0, options["character_length"] - sum(len(text) for text, bar in parts if bar is None))
    full = cells * percent // 100
    counts = {"full": full, "empty": cells - full}
    pieces = [((options[bar] * counts[bar])[:counts[bar]], options[f"{bar}_style"]) if bar else (text, options["text_style"]) for text, bar in parts]
    pieces = [piece for piece in pieces if piece[0]]
    # An empty `{out}` at the end leaves a trailing space.
    if pieces and pieces[-1][1] == options["text_style"]:
        pieces[-1] = (pieces[-1][0].rstrip(), pieces[-1][1])
    return [piece for piece in pieces if piece[0]]


def _draw(root: Path | None) -> None:
    """Publish the saved answer under `root`, if there is one; nothing draws without the REPL."""
    saved = _load(root) if root is not None else {}
    if not isinstance(saved.get("percent"), int):
        return
    with _LOCK:
        options = _STATE["options"]
    try:
        use("layout", "publish")(CELL, _pieces(saved, options))
    except LookupError:
        pass


def _refresh(session: Session, root: Path) -> None:
    try:
        weekly = _weekly(_fetch(root))
        now = time.time()
        _save(root, {"checked_at": now, "measured_at": now, **weekly})
        with _LOCK:
            _STATE["failing"] = None
        _draw(root)
    except urllib.error.HTTPError as exc:
        _report(session, f"{URL} answered {exc.code}")
    except Exception as exc:  # noqa: BLE001 - a usage check must never fail the session; it is reported instead
        _report(session, f"{type(exc).__name__}: {exc}")
    finally:
        with _LOCK:
            _STATE["running"] = False


def _check(session: Session) -> None:
    """Redraw the saved answer, and start a fetch when the interval has passed since the last attempt."""
    if session.headless:
        return
    root = Path(session.root)
    with _LOCK:
        _STATE["root"] = root
    _draw(root)
    saved = _load(root)
    with _LOCK:
        # A save with no `measured_at` cannot be projected, so this process fetches it once whatever the interval.
        unmeasured = "measured_at" not in saved and not _STATE["tried"]
        if _STATE["running"] or (not unmeasured and time.time() - saved.get("checked_at", 0) < INTERVAL_HOURS * 3600):
            return
        _STATE["running"] = _STATE["tried"] = True
    # Stamped before the fetch, so a failing endpoint is retried once per interval rather than every turn.
    try:
        _save(root, {**saved, "checked_at": time.time()})
    except OSError as exc:
        _report(session, f"{STATE} not written: {exc.strerror or exc}")
    threading.Thread(target=_refresh, args=(session, root), name="claude-usage", daemon=True).start()


@hook("SessionStart")
def _started(session: Session, **_) -> None:
    _check(session)


@hook("TurnStart")
def _turn(session: Session, **_) -> None:
    _check(session)


@service("layout:claude_usage")
def cell(**options) -> None:
    """Take the skin cell's options, each checked, and redraw; a bad or unknown option is reported once and keeps its default. Never raises."""
    chosen = dict(DEFAULTS)
    for name, value in options.items():
        if name not in CHECKS:
            _report(None, f"option {name} is not an option; the options are {', '.join(CHECKS)}")
        elif not CHECKS[name][1](value):
            _report(None, f"option {name} must be {CHECKS[name][0]}, not {value!r}; the default is drawn")
        else:
            chosen[name] = value
    with _LOCK:
        _STATE["options"] = chosen
        root = _STATE["root"]
    _draw(root)


# The protocol client (`_Record`, `_View`, `_error`, `_wire`, `_unwire`, `_serve`) follows howto-plugin-protocol.md; un ships no shared client, so each plugin carries its own.
class _Record(SimpleNamespace):
    """A record un sent, read by attribute, crossing back under its own `$type`."""


class _View(SimpleNamespace):
    """A session as un sent it: its fields by attribute, its `report` asked of un, crossing back as its id."""

    def report(self, source: str, text: str) -> None:
        _ASK("session.report", [self, source, text])


def _error(error: dict) -> Exception:
    """The exception for un's error reply to a request, as un would raise it in process."""
    code, message, data = error.get("code"), error.get("message", ""), error.get("data") or {}
    if code == -32005:
        # un's ProviderError and its kinds, such as `credential:token`'s NotAuthorized, keep their name for `_report`.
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
    """Serve un over the plugin channel until end-of-file: each of un's requests on a thread of its own, un's answers asked as requests, and the process group ended at end-of-file, even while a call runs."""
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
        ident, slot = f"claude_usage-{next(ids)}", [threading.Event(), None]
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
            if message["method"] == "hook" and params.get("name") in _HOOKS:
                value = _HOOKS[params["name"]][1](**_unwire(params.get("kwargs", {})))
            elif message["method"] == "service" and params.get("key") in _SERVICES:
                value = _SERVICES[params["key"]](*_unwire(params.get("args", [])), **_unwire(params.get("kwargs", {})))
            else:
                raise LookupError(f"claude_usage serves no {message['method']} {params.get('key') or params.get('name')!r}")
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
