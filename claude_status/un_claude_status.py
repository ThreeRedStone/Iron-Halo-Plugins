"""The Claude API's state from status.claude.com in the REPL's `claude_status` cell. Every un process placing the cell shares one status file, `claude_status.json` in un_home's `.un/` (the project's `.un/` without a un_home): each re-reads it every `TICK` seconds, and once it is `INTERVAL` seconds old the one process holding its lock reads the status page's components feed and rewrites it. The API component is drawn green, yellow, orange or red, and grey while no fresh status is known."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:
    # rat-tail: without fcntl (Windows) every process fetches on its own; msvcrt.locking is the upgrade.
    fcntl = None

from un import REGISTRY, notice, service, use, user_scope

UN_PLUGIN = {"description": "The Claude API's state on status.claude.com, polled once for every un on the host and drawn in a REPL cell"}

CELL = "claude_status"
URL = "https://status.claude.com/api/v2/components.json"
# The "Claude API (api.anthropic.com)" component, by its id, which outlives a rename.
COMPONENT = "k8w3r06qmzrp"
STATE, LOCK = "claude_status.json", "claude_status.lock"
# rat-tail: constants, since the cli refuses a top-level config table an aftermarket plugin would own (issue 454); a config key is the upgrade.
INTERVAL = 60.0
TICK = 5.0
# A status older than this is no longer drawn in colour: no process has managed to refresh it.
STALE = 3 * INTERVAL
TIMEOUT = 10.0
# Each state's skin role and its default, hex so the terminal's palette cannot repaint it; a skin's [roles] overrides any of them.
ROLES = {"claude_status_ok": "#3fb950", "claude_status_degraded": "#d29922", "claude_status_partial": "#db6d28", "claude_status_major": "#f85149", "claude_status_unknown": "#6e7681"}
COLOURS = {"operational": "claude_status_ok", "degraded_performance": "claude_status_degraded", "under_maintenance": "claude_status_degraded", "partial_outage": "claude_status_partial", "major_outage": "claude_status_major"}
UNKNOWN = "claude_status_unknown"
DEFAULTS = {"text": "A:●"}

_LOCK = threading.Lock()
_STATE: dict = {"thread": None, "options": dict(DEFAULTS), "dir": None, "own": {}}


def status() -> str | None:
    """The component's status as the feed gives it, or None when the feed cannot be read or does not list the component."""
    try:
        with urllib.request.urlopen(URL, timeout=TIMEOUT) as reply:
            components = json.load(reply)["components"]
        return next(c["status"] for c in components if c.get("id") == COMPONENT)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return None


def _read(folder: Path) -> dict:
    try:
        saved = json.loads((folder / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) and isinstance(saved.get("checked_at"), (int, float)) else {}


def _write(folder: Path, saved: dict) -> None:
    temp = folder / f"{STATE}.{os.getpid()}.tmp"
    temp.write_text(json.dumps(saved), encoding="utf-8")
    temp.replace(folder / STATE)


def _fetch(folder: Path) -> None:
    """Fetch and save the status, unless another process holds the lock or saved a fresh one meanwhile. A status that cannot be saved is kept for this process alone."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handle = open(folder / LOCK, "a")  # noqa: SIM115 - closed by the with below; an unopenable lock falls through to an unlocked fetch
    except OSError:
        _refresh(folder)
        return
    with handle:
        if fcntl is not None:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        _refresh(folder)


def _refresh(folder: Path) -> None:
    if time.time() - _read(folder).get("checked_at", 0) < INTERVAL:
        return
    saved = {"checked_at": time.time(), "status": status()}
    _STATE["own"] = saved
    try:
        _write(folder, saved)
    except OSError:
        pass  # drawn from `own` instead


def _current(folder: Path) -> dict:
    """The newer of the shared file and this process's own fetch."""
    return max(_read(folder), _STATE["own"], key=lambda saved: saved.get("checked_at", 0))


def _colour(saved: dict) -> str:
    if time.time() - saved.get("checked_at", 0) >= STALE:
        return UNKNOWN
    return COLOURS.get(saved.get("status"), UNKNOWN)


def _draw(colour: str) -> None:
    try:
        use("layout", "publish")(CELL, [(_STATE["options"]["text"], colour)])
    except LookupError:
        pass  # the REPL plugin is off, so nothing draws


def _poll(me, folder: Path) -> None:
    """Every TICK seconds, fetch when the shared status is INTERVAL old and draw it, until `me` is no longer the registered cell marker, as after a drop or a fresh import."""
    while REGISTRY["service"].get(f"layout:{CELL}") is me:
        if time.time() - _current(folder).get("checked_at", 0) >= INTERVAL:
            _fetch(folder)
        _draw(_colour(_current(folder)))
        time.sleep(TICK)


@service(f"roles:{CELL}")
def roles() -> dict[str, str]:
    """The cell's skin roles at their defaults."""
    return dict(ROLES)


@service(f"layout:{CELL}")
def cell(**options) -> None:
    """Take the skin cell's options, draw what the shared file holds, and start the poller once; a bad or unknown option is a launch line and keeps its default. Never raises."""
    chosen = dict(DEFAULTS)
    for name, value in options.items():
        if name not in DEFAULTS:
            notice(f"un: claude_status: option {name} is not an option; the only option is text")
        elif not isinstance(value, str) or not value:
            notice(f"un: claude_status: option {name} must be a non-empty string, not {value!r}; the default is drawn")
        else:
            chosen[name] = value
    with _LOCK:
        _STATE["options"] = chosen
        if _STATE["dir"] is None:
            _STATE["dir"] = user_scope() or Path.cwd() / ".un"
        folder = _STATE["dir"]
        _draw(_colour(_current(folder)))
        thread = _STATE["thread"]
        if thread is None or not thread.is_alive():
            _STATE["thread"] = threading.Thread(target=_poll, args=(cell, folder), name="claude-status", daemon=True)
            _STATE["thread"].start()
