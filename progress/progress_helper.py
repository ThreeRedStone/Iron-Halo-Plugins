#!/usr/bin/env python3
"""
Plugin-name: progress

Runs one progress source for un's progress plugin. A ProgressSource hook's `run:` names this script, then `--key <key>`, one or more `--watch <glob>`, `--` and the measuring script; un's payload arrives on stdin. On `discover` it records its key and globs. On a fire for its own key it runs the measuring script with the payload on stdin and records the report line. Both are printed to stdout, which the hook's `publish: progress` hands to the plugin."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

# Under un's 120 s hook bound, so a hung script ends as this helper's error line rather than un's timeout.
TIMEOUT = 100


def _args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(prog="progress_helper.py")
    parser.add_argument("--key", required=True)
    parser.add_argument("--watch", action="append", required=True)
    if "--" not in argv or argv[-1] == "--":
        parser.error("name the measuring script after --")
    cut = argv.index("--")
    return parser.parse_args(argv[:cut]), argv[cut + 1:]


def _measure(command: list[str], raw: str, root: str) -> dict:
    """The script's report, or {"error": why}."""
    script = Path(command[0])
    if not script.is_absolute():
        script = Path(__file__).resolve().parent / script  # beside the helper, from either .un/hooks
    try:
        done = subprocess.run([str(script), *command[1:]], input=raw, capture_output=True, text=True, timeout=TIMEOUT, cwd=root, check=False)
    except subprocess.TimeoutExpired:
        return {"error": f"{script.name} timed out after {TIMEOUT}s"}
    except OSError as exc:
        return {"error": f"{script.name} could not run: {exc.strerror}"}
    if done.returncode != 0:
        return {"error": f"{script.name} exited {done.returncode}: {done.stderr.strip()[-200:]}"}
    try:
        report = json.loads(done.stdout)
    except ValueError:
        report = None
    if not isinstance(report, dict) or type(report.get("done")) is not int or type(report.get("total")) is not int:
        return {"error": f"{script.name} printed no object with integer done and total: {done.stdout.strip()[:200]!r}"}
    return report


def main(argv: list[str]) -> int:
    opts, command = _args(argv)
    raw = sys.stdin.read()
    payload = json.loads(raw)
    root = payload.get("project_root", "")
    if not root:
        print("progress_helper.py: the payload names no project root", file=sys.stderr)
        return 1
    if payload.get("reason") == "discover":
        line = {"key": opts.key, "watch": opts.watch}
    elif payload.get("key") != opts.key:
        return 0
    else:
        line = {**_measure(command, raw, root), "key": opts.key}
    print(json.dumps(line))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
