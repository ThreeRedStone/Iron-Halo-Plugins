"""
Plugin-name: socket

The `socket:send` request: a drop-in tool sends one JSON message to a local unix-socket endpoint the operator lists in `endpoints.toml` beside this module, and gets that endpoint's one-line JSON reply. un wraps the message in an envelope whose `un` stamp it fills from the calling session and its own process, never from the caller; `confined` says the session's commands run in sandbox mode 2's jail, as `[sandbox]` reads at the call, and proves nothing about who connected (any unconfined process of this uid can write an envelope). Linux only.

rat-tail: one exchange per send, with no held connection and no push; a held connection keyed on the run id is the upgrade.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import signal
import socket
import struct
import threading
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

# Run as `python -m un_socket` it is an out-of-process plugin speaking un's plugin protocol (`howto-plugin-protocol.md`), and `un` is not importable.
OUT_OF_PROCESS = __name__ == "__main__"
if not OUT_OF_PROCESS:
    from un import MAIN, Session, jail_reach, offer, path_match, use

UN_PLUGIN = {"description": "socket:send, one stamped JSON exchange with an operator-listed local unix socket"}

ENDPOINTS = Path(__file__).with_name("endpoints.toml")
# The drop-in channel's line cap, restated since un does not export MAX_REQUEST.
MAX_LINE = 1048576
_UCRED = struct.Struct("3i")  # struct ucred: pid, uid, gid
KEYS = ("path", "agents", "roots", "timeout")


def _absolute(value) -> bool:
    return isinstance(value, str) and Path(value).is_absolute()


def endpoints() -> dict[str, dict]:
    """Every endpoint in `ENDPOINTS`, each entry checked, or ValueError naming the file and the entry; never a partial set."""
    try:
        with ENDPOINTS.open("rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ValueError(f"cannot read {ENDPOINTS}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{ENDPOINTS} is not valid TOML: {exc}") from exc
    if extra := sorted(set(data) - {"endpoints"}):
        raise ValueError(f"{ENDPOINTS}: unknown key(s) {', '.join(extra)}; it holds only [endpoints.<name>] tables")
    table = data.get("endpoints", {})
    if not isinstance(table, dict):
        raise ValueError(f"{ENDPOINTS}: endpoints must be [endpoints.<name>] tables")  # noqa: TRY004 - a config fault, raised as its siblings are
    for name, entry in table.items():
        where = f"{ENDPOINTS} [endpoints.{name}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: not a table")  # noqa: TRY004 - as above
        if missing := [key for key in KEYS if key not in entry]:
            raise ValueError(f"{where}: missing {', '.join(missing)}")
        if extra := sorted(set(entry) - set(KEYS)):
            raise ValueError(f"{where}: unknown key(s) {', '.join(extra)}")
        if not _absolute(entry["path"]):
            raise ValueError(f"{where}: path must be an absolute path")
        if not (isinstance(entry["agents"], list) and all(isinstance(agent, str) for agent in entry["agents"])):
            raise ValueError(f"{where}: agents must be a list of agent names")
        if not (isinstance(entry["roots"], list) and all(_absolute(root) for root in entry["roots"])):
            raise ValueError(f"{where}: roots must be a list of absolute project roots")
        timeout = entry["timeout"]
        if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not (math.isfinite(timeout) and timeout > 0):
            raise ValueError(f"{where}: timeout must be a positive number of seconds")
    return table


SEND = "Send message, a JSON object, to the endpoint named in the socket plugin's endpoints.toml, stamped by un with the calling session; the result is the endpoint's one JSON-object reply"


def send(session: Session, endpoint: str | None = None, message: dict | None = None) -> dict:
    """Every refusal that needs no connection comes first: the arguments, the endpoint file, the endpoint's agents and roots, a confined jail's reach, the line cap. An argument not named here is the channel's TypeError."""
    if not isinstance(endpoint, str):
        raise ValueError("endpoint must be a string naming an entry in endpoints.toml")  # noqa: TRY004 - a malformed request, ValueError as permissions:path raises
    if not isinstance(message, dict):
        raise ValueError("message must be a JSON object")  # noqa: TRY004 - as above
    table = endpoints()
    if endpoint not in table:
        raise LookupError(f"unknown endpoint {endpoint!r}; {ENDPOINTS} lists {', '.join(sorted(table)) or 'none'}")
    entry = table[endpoint]
    agent = session.agent or MAIN
    if agent not in entry["agents"]:
        raise PermissionError(f"endpoint {endpoint!r} does not admit agent {agent!r}")
    # Admitting, so exact once both sides are resolved (ADR-0045): a root's subdirectory or sibling is another project.
    root = session.root.resolve().as_posix()
    if root not in {Path(listed).resolve().as_posix() for listed in entry["roots"]}:
        raise PermissionError(f"endpoint {endpoint!r} does not admit project root {root}")
    target = Path(entry["path"]).resolve()
    reach = jail_reach(session)
    if reach is not None and (hit := next((place for place in reach if path_match(target, under=(Path(place).resolve(),), fold=True)), None)):
        raise PermissionError(f"endpoint {endpoint!r}: {target} is or lies under {hit}, which this session's jail binds")
    try:
        run = use("agents", "run_id")(session)
    except LookupError:
        run = None
    # un's pid: this process in process, the parent that started it out of process.
    stamp = {"session": session.id, "agent": agent, "run": run, "root": root, "pid": os.getppid() if OUT_OF_PROCESS else os.getpid(), "uid": os.getuid(), "confined": reach is not None}
    line = json.dumps({"un": stamp, "message": message}, allow_nan=False).encode()
    if len(line) > MAX_LINE:
        raise ValueError(f"endpoint {endpoint!r}: the message makes a {len(line)}-byte line, over the {MAX_LINE}-byte cap")
    return exchange(endpoint, target.as_posix(), line, entry["timeout"])


def _peer_uid(sock: socket.socket) -> int:
    """The listener's uid as the kernel recorded it at connect."""
    return _UCRED.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size))[1]


@contextmanager
def _named(endpoint: str, path: str, timeout: float):
    try:
        yield
    except TimeoutError as exc:
        raise TimeoutError(f"endpoint {endpoint!r}: no reply within {timeout}s") from exc
    except OSError as exc:
        raise ConnectionError(f"endpoint {endpoint!r} ({path}): {exc}") from exc


def exchange(endpoint: str, path: str, line: bytes, timeout: float) -> dict:
    """One connection: connect, refuse a listener of another uid, write `line`, read one reply line, close. `timeout` bounds the whole exchange, not each operation, so a trickling listener cannot hold the drop-in past it."""
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        if (left := deadline - time.monotonic()) <= 0:
            raise TimeoutError
        return left

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        with _named(endpoint, path, timeout):
            sock.settimeout(remaining())
            sock.connect(path)
            uid = _peer_uid(sock)
        if uid != os.getuid():
            raise PermissionError(f"endpoint {endpoint!r}: its listener runs as uid {uid}, not un's uid {os.getuid()}")
        reply = bytearray()
        with _named(endpoint, path, timeout):
            sock.settimeout(remaining())
            sock.sendall(line + b"\n")
            while b"\n" not in reply and len(reply) <= MAX_LINE:
                sock.settimeout(remaining())
                if not (chunk := sock.recv(65536)):
                    break
                reply += chunk
    first = bytes(reply).partition(b"\n")[0]
    if len(first) > MAX_LINE:
        raise ValueError(f"endpoint {endpoint!r}: reply line over {MAX_LINE} bytes")
    if not first.strip():
        raise ConnectionError(f"endpoint {endpoint!r}: closed without replying")
    try:
        answer = json.loads(first)
    except ValueError as exc:
        raise ValueError(f"endpoint {endpoint!r}: reply is not JSON: {exc}") from exc
    if not isinstance(answer, dict):
        raise ValueError(f"endpoint {endpoint!r}: reply is not one JSON object")  # noqa: TRY004 - a bad reply, ValueError as its siblings are
    return answer


if not OUT_OF_PROCESS:
    offer("socket:send", SEND)(send)


def _protocol() -> None:
    """Serve `socket:send` over the plugin channel: each call from un on a thread of its own, un's own answers (`MAIN`, `jail_reach`, `path_match`, `use`) asked as requests, and the process group ended at end-of-file, even while a send runs."""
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
        ident, slot = f"socket-{next(ids)}", [threading.Event(), None]
        waits[ident] = slot
        params = {"args": args, "kwargs": kwargs or {}}
        if (cause := getattr(answering, "cause", None)) is not None:
            params["cause"] = cause
        write({"id": ident, "method": method, "params": params})
        slot[0].wait()
        if "error" in (reply := slot[1]):
            error = reply["error"]
            raise (LookupError if error.get("code") == -32004 else RuntimeError)(error.get("message"))
        return reply["result"]["value"]

    def path(value) -> dict:
        return {"$path": Path(value).as_posix()}

    def view(session: dict) -> SimpleNamespace:
        return SimpleNamespace(id=session["$session"], agent=session["agent"], root=Path(session["root"]["$path"]), ref={"$session": session["$session"]})

    # un sends a plain dict's `$` key with one more `$` and reads one off what comes back, so `$`-keyed data crosses unchanged.
    def unwire(value):
        if isinstance(value, dict):
            return {key[1:] if key.startswith("$$") else key: unwire(item) for key, item in value.items()}
        return [unwire(item) for item in value] if isinstance(value, list) else value

    def wire(value):
        if isinstance(value, dict):
            return {f"${key}" if key.startswith("$") else key: wire(item) for key, item in value.items()}
        return [wire(item) for item in value] if isinstance(value, list) else value

    globals().update(
        jail_reach=lambda session: ask("jail_reach", [session.ref]),
        path_match=lambda target, *, under, fold: ask("path_match", [path(target)], {"under": [path(place) for place in under], "fold": fold}),
        use=lambda namespace, name: lambda session: ask("use", [namespace, name, session.ref]),
    )

    def run(message: dict) -> None:
        params = message.get("params") or {}
        answering.cause = message["id"]
        try:
            if message["method"] != "request" or params.get("name") != "socket:send":
                raise LookupError(f"socket serves no {message['method']} {params.get('name')!r}")
            # Asked on a call's thread, never the reader's, which must stay free to read the answer.
            if "MAIN" not in globals():
                globals()["MAIN"] = ask("MAIN", [])
            value = send(view(params["session"]), **unwire(params.get("args", {})))
            write({"id": message["id"], "result": {"value": wire(value)}})
        except Exception as exc:  # noqa: BLE001 - every refusal is the call's error reply, carrying its type as un's own would
            write({"id": message["id"], "error": {"code": -32004 if isinstance(exc, LookupError) else -32000, "message": str(exc), "data": {"type": type(exc).__name__}}})

    for line in channel.makefile("rb"):
        message = json.loads(line)
        if "method" not in message:
            if (slot := waits.pop(message.get("id"), None)) is not None:
                slot[1] = message
                slot[0].set()
        elif message["method"] == "initialize":
            write({"id": message["id"], "result": {"protocolVersion": 1, "description": UN_PLUGIN["description"], "requests": [{"name": "socket:send", "description": SEND}]}})
        elif "id" in message:
            threading.Thread(target=run, args=(message,), daemon=True).start()
    # End-of-file: un has ended, however it ended; a send still running ends with the group.
    os.killpg(0, signal.SIGKILL)


if OUT_OF_PROCESS:
    _protocol()
