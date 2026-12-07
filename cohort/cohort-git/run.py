#!/usr/bin/env python3
"""CohortGit: `run.py commit <message>`, `run.py commit-main <message>`, `run.py merge <lane>`, `run.py close <lane>`.

Who called it and the lane's state come from the calling session over un's tool channel (the cohort plugin's `cohort:lane` request), so the plugin stays the one definition of the mailbox, a lane's stage and its launcher. Every check runs before the first git write, a failed write reports what it left behind, and git runs without a shell.
"""

import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

COMMANDS = ("commit", "commit-main", "merge", "close")
GIT_TIMEOUT = 60
# cohort-git.md's `timeout` (1200) covers this plus close's ten git calls at GIT_TIMEOUT each.
CLEANUP_TIMEOUT = 300
READ_ONLY = "Read-only file system"
# `git merge-tree --write-tree` predicts a merge without touching the working tree or index; it arrived in 2.38.
MERGE_TREE = (2, 38)
BUSY = ("working", "asking", "waiting", "unknown")


class Refused(Exception):
    """A refusal or a failed step, printed as the answer with exit status 1; the message says which, and what was left behind."""


# The stdlib client from un's drop-in tool how-to, copied because a drop-in imports nothing from un (ADR-0038).
def ask(name, args=None, timeout=10):
    """The result of one offered request; RuntimeError when there is no answer."""
    fd = os.environ.get("UN_CHANNEL")
    if fd is None:
        raise RuntimeError("no channel: this tool was not run by un")
    # fromfd duplicates the descriptor, so closing this socket leaves the channel open for the next request.
    with socket.fromfd(int(fd), socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(timeout)
        channel.sendall(json.dumps({"type": "request", "id": 1, "name": name, "args": args or {}}).encode() + b"\n")
        line = channel.makefile("rb").readline()
    if not line:
        raise RuntimeError(f"{name}: the channel is closed")
    reply = json.loads(line)
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["result"]


def lane(name: str | None = None) -> dict:
    """The cohort plugin's answer about lane `name`, or about the calling session's own lane."""
    try:
        return ask("cohort:lane", {"lane": name} if name is not None else {})
    except (RuntimeError, OSError, ValueError) as exc:
        # An error reply over a live channel is the plugin's own refusal, such as an unknown lane, and is passed on as written.
        if os.environ.get("UN_CHANNEL") is None or isinstance(exc, (OSError, ValueError)) or str(exc).startswith(("no offered request", "cohort:lane: the channel is closed")):
            raise Refused(f"cannot ask the calling session about its cohort ({exc}); CohortGit runs only as a tool of a un session with the cohort plugin enabled") from None
        raise Refused(str(exc)) from None


def git(where: Path, *argv: str, write: bool = False) -> subprocess.CompletedProcess:
    """`git -C where argv`, no shell; a write refused for a read-only file system is explained, a timed-out write raises Refused, and a timed-out read returns exit 124."""
    try:
        done = subprocess.run(["git", "-C", str(where), *argv], capture_output=True, text=True, timeout=GIT_TIMEOUT, check=False)
    except FileNotFoundError:
        raise Refused("git is not on the PATH this tool was given") from None
    except subprocess.TimeoutExpired:
        # A write killed mid-run may have done part of its work, so no caller may report it as having changed nothing.
        if write:
            raise Refused(f"git {argv[0]} timed out after {GIT_TIMEOUT}s in {where} and may have partly run; check {where} by hand before running CohortGit again") from None
        return subprocess.CompletedProcess(argv, 124, "", f"git {argv[0]} timed out after {GIT_TIMEOUT}s")
    if write and done.returncode != 0 and READ_ONLY in done.stderr:
        raise Refused(f"git {argv[0]} could not write: this runs inside sandbox mode 2's jail, where the checkout's read-only .git/ cannot be written. Run this step with the sandbox off or in mode 1, or by hand. git said: {done.stderr.strip()}")
    return done


def must(where: Path, *argv: str, write: bool = False) -> str:
    """git's stdout, stripped; Refused with git's message when it fails."""
    done = git(where, *argv, write=write)
    if done.returncode != 0:
        raise Refused(f"git {' '.join(argv)} failed in {where}: {(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def commit(message: str) -> str:
    if not message.strip():
        raise Refused("commit needs a message: one non-blank argument")
    mine = lane()
    if mine.get("lane") is None:
        raise Refused("this session joined no lane, so it has no lane worktree to commit; commit runs in a lane, and its launcher uses merge")
    if not mine.get("worktree"):
        raise Refused(f"lane {mine['lane']} records no worktree, so there is nothing to commit")
    # lane.json records the folder the lane's REPL opened in, which may sit below the worktree's top.
    top = Path(must(Path(mine["worktree"]), "rev-parse", "--show-toplevel"))
    # A lane joined by hand in the main worktree would otherwise commit every change on the checkout's own branch.
    if must(top, "rev-parse", "--path-format=absolute", "--git-dir") == must(top, "rev-parse", "--path-format=absolute", "--git-common-dir"):
        raise Refused(f"lane {mine['lane']} records {top}, the checkout's main worktree, so nothing was committed; commit runs only in a lane's own linked worktree")
    branch = must(top, "rev-parse", "--abbrev-ref", "HEAD")
    return add_and_commit(top, branch, message)


def add_and_commit(top: Path, branch: str, message: str) -> str:
    """Stage every change in `top` and commit it on `branch`, answering with the commit and its files."""
    must(top, "add", ".", write=True)
    staged = git(top, "diff", "--cached", "--quiet")
    if staged.returncode == 0:
        return f"nothing to commit: {top} has no changes; {branch} stays at {must(top, 'rev-parse', '--short', 'HEAD')}"
    if staged.returncode != 1:
        raise Refused(f"git diff --cached failed in {top}: {staged.stderr.strip()}")
    must(top, "commit", "-q", "-m", message, write=True)
    files = must(top, "show", "--name-only", "--format=", "HEAD").splitlines()
    return "\n".join([f"committed {must(top, 'rev-parse', '--short', 'HEAD')} on {branch} in {top}, {len(files)} file(s):", *(f"  {name}" for name in files)])


def commit_main(message: str) -> str:
    if not message.strip():
        raise Refused("commit-main needs a message: one non-blank argument")
    mine = lane()
    if mine.get("lane") is not None:
        raise Refused(f"this session is lane {mine['lane']}, so nothing was committed; a lane commits its own worktree with commit")
    top, branch = checkout()
    common = must(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    # The main worktree is never a lane's own, so a lane joined there by hand, or its stale lane.json, does not block it.
    if must(top, "rev-parse", "--path-format=absolute", "--git-dir") != common:
        owner = lane_in(Path(common), top.resolve())
        if owner is not None:
            raise Refused(f"{top} is lane {owner}'s worktree, so nothing was committed; a lane commits its own worktree with commit from within that lane")
    # Committing now would conclude the operator's merge with whatever is staged.
    if git(top, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        raise Refused(f"there is a merge in progress in {top}; conclude it there first. CohortGit changed nothing")
    return add_and_commit(top, branch, message)


def lane_in(common: Path, top: Path) -> str | None:
    """The lane whose `lane.json` records a folder inside worktree `top`, or None; a record that is unreadable or whose folder is gone counts as no lane."""
    for record in sorted((common / "un-cohort").glob("*/lane.json")):
        try:
            where = json.loads(record.read_text(encoding="utf-8")).get("worktree")
        except (OSError, ValueError, AttributeError):
            continue
        if not where or not Path(where).is_dir():
            continue
        found = git(Path(where), "rev-parse", "--show-toplevel")
        if found.returncode == 0 and Path(found.stdout.strip()).resolve() == top:
            return record.parent.name
    return None


def git_version() -> tuple[int, ...]:
    words = git(Path.cwd(), "--version").stdout.split()
    try:
        return tuple(int(part) for part in words[2].split(".")[:2])
    except (IndexError, ValueError):
        raise Refused(f"cannot read git's version from {' '.join(words)!r}") from None


def worktrees(top: Path) -> set[Path]:
    """The worktrees git has registered for the checkout `top` belongs to, resolved."""
    return set(registrations(top))


def registrations(top: Path) -> dict[Path, str | None]:
    """Each worktree git has registered for the checkout `top` belongs to, resolved, with the branch checked out there, or None when detached."""
    # rat-tail: newline-separated porcelain misreads a worktree path holding a newline; `--porcelain -z` (git 2.36+) is the upgrade.
    found, where = {}, None
    for line in must(top, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            where = Path(line[len("worktree "):]).resolve()
            found[where] = None
        elif line.startswith("branch refs/heads/") and where is not None:
            found[where] = line[len("branch refs/heads/"):]
    return found


def lane_branch(found: dict, top: Path) -> tuple[Path, str]:
    """The lane's worktree top and the branch checked out there; the worktree must be another worktree of the caller's checkout `top`, since the lane writes lane.json itself."""
    if not found.get("worktree"):
        raise Refused(f"lane {found['lane']} never joined, so CohortGit does not know its worktree or branch")
    lane_top = Path(must(Path(found["worktree"]), "rev-parse", "--show-toplevel")).resolve()
    if lane_top not in worktrees(top) or lane_top == top.resolve():
        raise Refused(f"lane {found['lane']} records {lane_top} as its worktree, which is not another worktree of {top}, so nothing was changed")
    return lane_top, must(lane_top, "symbolic-ref", "--short", "HEAD")


def checkout() -> tuple[Path, str]:
    """The caller's worktree top, where un ran this tool, and the branch checked out there."""
    top = Path(must(Path.cwd(), "rev-parse", "--show-toplevel"))
    return top, must(top, "rev-parse", "--abbrev-ref", "HEAD")


def mailbox(found: dict, top: Path) -> Path:
    """The lane's mailbox folder as the plugin named it, refused unless it is this checkout's `<common dir>/un-cohort/<lane>`."""
    folder = Path(found["folder"]).resolve()
    if folder != Path(must(top, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() / "un-cohort" / found["lane"]:
        raise Refused(f"lane {found['lane']}'s mailbox {folder} is not in this checkout's cohort mailbox, so nothing was changed")
    return folder


def launched(name: str, command: str) -> dict:
    """The plugin's answer about lane `name`, refused unless the caller launched it and it is not at work."""
    found = lane(name)
    if not found.get("launcher"):
        raise Refused(f"this session did not launch lane {name}, so it may not {command} it; only the session that launched the lane may")
    if found.get("stage") in BUSY:
        raise Refused(f"lane {name} is {found['stage']}; {command} refuses a lane that is {', '.join(BUSY[:-1])} or {BUSY[-1]}, so run it once the lane reports ready, blocked, failed or dropped")
    return found


def merge(name: str) -> str:
    found = launched(name, "merge")
    top, current = checkout()
    # A merge the operator has not concluded is theirs; git would refuse anyway, and the refusal must not read as one CohortGit left.
    if git(top, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        raise Refused(f"there is a merge in progress in {top}; conclude it there first. CohortGit changed nothing")
    mailbox(found, top)
    top_lane, branch = lane_branch(found, top)
    if must(top_lane, "status", "--porcelain"):
        raise Refused(f"lane {name}'s worktree {top_lane} has uncommitted changes; run CohortGit commit in lane {name} first, then merge")
    if git_version() < MERGE_TREE:
        raise Refused(f"merge needs git {'.'.join(map(str, MERGE_TREE))} or later, for `git merge-tree --write-tree`; this git is older. Merge by hand: git merge --no-ff {branch}")
    if git(top, "merge-base", "--is-ancestor", branch, "HEAD").returncode == 0:
        return f"lane {name}'s branch {branch} is already merged into {current}; nothing to do"
    # The prediction writes the merged tree's objects into .git/, so a read-only .git/ is explained as for any write.
    predicted = git(top, "merge-tree", "--write-tree", "--name-only", "--no-messages", "HEAD", branch, write=True)
    # Exit 1 with a tree id on stdout is a conflict; exit 1 with nothing on stdout is git refusing the inputs.
    if predicted.returncode == 1 and predicted.stdout.strip():
        files = predicted.stdout.split("\n")[1:]
        listed = "\n".join(f"  {path}" for path in files if path)
        raise Refused(f"merging {branch} into {current} would conflict in:\n{listed}\nNothing was changed. To merge by hand, in {top}:\n  git merge --no-ff {branch}\nthen resolve each file, git add it, and git commit.")
    if predicted.returncode != 0:
        raise Refused(f"git merge-tree could not predict the merge of {branch}: {(predicted.stderr or predicted.stdout).strip()}")
    done = git(top, "merge", "--no-ff", "--no-edit", branch, write=True)
    # The checkout can move between the prediction and the merge; a conflict then leaves a merge in progress.
    if done.returncode != 0 and git(top, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        raise Refused(f"git merge of {branch} into {current} stopped on a conflict the prediction did not see, and {top} is now mid-merge. Resolve it there, or undo it with: git merge --abort\n{(done.stdout or done.stderr).strip()}")
    if done.returncode != 0:
        raise Refused(f"git refused the merge of {branch} into {current}, and nothing was merged: {(done.stderr or done.stdout).strip()}")
    files = must(top, "diff", "--name-only", "HEAD^1", "HEAD").splitlines()
    return "\n".join([f"merged {branch} into {current} as {must(top, 'rev-parse', '--short', 'HEAD')} in {top}, {len(files)} file(s) brought in:", *(f"  {path}" for path in files)])


def close(name: str) -> str:
    found = launched(name, "close")
    top, current = checkout()
    folder = mailbox(found, top)
    terminal = f"Lane {name}'s terminal and REPL are still open; close them yourself."
    if not found.get("worktree"):
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            raise Refused(f"the mailbox {folder} of lane {name}, which never joined, could not be removed: {exc}") from None
        return f"removed lane {name}'s mailbox {folder}. Lane {name} never joined, so CohortGit does not know its worktree and branch: any worktree and branch its launch made were left. {terminal}{cleanup(found, None)}"
    if not Path(found["worktree"]).is_dir():
        return close_gone(name, found, top, folder, terminal)
    top_lane, branch = lane_branch(found, top)
    ahead = must(top, "rev-list", "--oneline", f"HEAD..{branch}")
    if ahead:
        listed = "\n".join(f"  {line}" for line in ahead.splitlines())
        raise Refused(f"{branch} holds commits {current} does not have, so nothing was removed; merge lane {name} first:\n{listed}")
    if must(top_lane, "status", "--porcelain"):
        raise Refused(f"lane {name}'s worktree {top_lane} has uncommitted changes, so nothing was removed; run CohortGit commit in lane {name}, then merge it")
    try:
        removed = git(top, "worktree", "remove", str(top_lane), write=True)
    except Refused as exc:
        raise Refused(f"{exc}. It was removing the worktree {top_lane}, which may be partly gone; the branch {branch} and the mailbox were kept") from None
    # git can unregister the worktree, or delete part of it, before it fails.
    if removed.returncode != 0:
        try:
            whole = top_lane in worktrees(top) and top_lane.is_dir()
        except Refused as exc:
            raise Refused(f"git worktree remove {top_lane} failed ({removed.stderr.strip()}), and checking what it left failed too: {exc}. {top_lane} may be partly removed; the branch {branch} and the mailbox were kept") from None
        if not whole:
            raise Refused(f"git worktree remove failed part-way: {top_lane} may be partly removed or unregistered; check it by hand. The branch {branch} and the mailbox were kept. git said: {removed.stderr.strip()}")
        raise Refused(f"git worktree remove {top_lane} failed, so nothing was removed: {removed.stderr.strip()}")
    try:
        deleted = git(top, "branch", "-d", branch, write=True)
    except Refused as exc:
        raise Refused(f"{exc}. The worktree {top_lane} was already removed; the mailbox was kept") from None
    if deleted.returncode != 0:
        raise Refused(f"removed the worktree {top_lane}, but git branch -d {branch} failed, so the branch and the mailbox were kept: {deleted.stderr.strip()}")
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        raise Refused(f"removed the worktree {top_lane} and the branch {branch}, but the mailbox {folder} could not be removed: {exc}") from None
    return f"closed lane {name}: removed its worktree {top_lane}, its branch {branch} and its mailbox. {terminal}{cleanup(found, top_lane)}"


def close_gone(name: str, found: dict, top: Path, folder: Path, terminal: str) -> str:
    """Close a lane whose recorded worktree folder no longer exists: drop any registration git still holds for it, delete its branch when git can name it and `git branch -d` accepts it, and remove the mailbox."""
    recorded = Path(found["worktree"]).resolve()
    listed = registrations(top)
    # lane.json may record a folder below the worktree's top, so the registration is the deepest one holding it.
    holding = [path for path in listed if path != top.resolve() and (path == recorded or path in recorded.parents)]
    where = max(holding, key=lambda path: len(path.parts), default=None)
    if where is not None and where.is_dir():
        raise Refused(f"lane {name} records {recorded}, which is gone, but its worktree {where} still exists, so nothing was removed; check {where} by hand")
    removed, left = [], []
    branch = None
    # With no registration left, the top lane.json recorded at join stands in for it; a record from before `top` existed has only the joined folder.
    gone = where or (Path(found["top"]).resolve() if found.get("top") else recorded)
    if where is None:
        left.append(f"its branch, if any: git holds no worktree registered at {recorded}, so CohortGit cannot name the branch")
    else:
        branch = listed[where]
        # remove accepts a registration whose folder is missing, and drops only that one where prune would drop every stale one.
        dropped = git(top, "worktree", "remove", str(where), write=True)
        if dropped.returncode != 0:
            raise Refused(f"lane {name}'s worktree {where} is already gone, but git worktree remove could not drop its registration, so nothing was removed: {(dropped.stderr or dropped.stdout).strip()}")
        removed.append(f"the stale worktree registration {where}")
        if branch is None:
            left.append(f"its branch, if any: {where} was registered on a detached HEAD, so CohortGit cannot name the branch")
    if branch is not None:
        if git(top, "show-ref", "--verify", "-q", f"refs/heads/{branch}").returncode != 0:
            left.append(f"no branch: {branch} no longer exists")
        else:
            deleted = git(top, "branch", "-d", branch, write=True)
            if deleted.returncode == 0:
                removed.append(f"the branch {branch}")
            else:
                left.append(f"the branch {branch}, since git branch -d refused it: {(deleted.stderr or deleted.stdout).strip()}")
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        raise Refused(f"lane {name}'s worktree {gone} was already gone; removed {', '.join(removed) or 'nothing'}, but the mailbox {folder} could not be removed: {exc}") from None
    removed.append("the mailbox")
    return f"closed lane {name}: its worktree {gone} was already gone. Removed: {'; '.join(removed)}. Left: {'; '.join(left) or 'nothing'}. {terminal}{cleanup(found, gone)}"


def cleanup(found: dict, worktree: Path | None) -> str:
    """Runs the cohort plugin's `close` command for a removed lane, in the main checkout, and reports how it ended and what it printed; "" when none is set. Never raises, so it cannot undo a close."""
    if "close_error" in found:
        return f"\nNo cleanup ran: {found['close_error']}"
    if not found.get("close"):
        return ""
    if worktree is None:
        return f"\nNo cleanup ran: lane {found['lane']} never joined, so its worktree is unknown."
    folder = Path(found["folder"])
    checkout = folder.parents[1].parent
    # The launch placeholders as the plugin's `_launch` replaces them, restated because a drop-in imports nothing from un or the plugin (ADR-0038).
    argv = [arg.replace("{lane}", found["lane"]).replace("{checkout}", str(checkout)).replace("{mailbox}", str(folder)).replace("{worktree}", str(worktree)) for arg in found["close"]]
    # A file rather than a pipe, so a grandchild still holding it after the kill cannot block the read.
    try:
        with tempfile.TemporaryFile() as out:
            try:
                proc = subprocess.Popen(argv, cwd=checkout, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as exc:
                return f"\nCleanup {shlex.join(argv)} could not start: {exc}"
            try:
                code = proc.wait(timeout=CLEANUP_TIMEOUT)
                ended = "finished" if code == 0 else f"exited {code}"
            except subprocess.TimeoutExpired:
                # The leader is not yet reaped, so its process group still exists to be killed.
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                ended = f"did not finish within {CLEANUP_TIMEOUT}s and was killed"
            out.seek(0)
            printed = out.read().decode(errors="replace").strip()
    except OSError as exc:
        return f"\nCleanup {shlex.join(argv)} could not run: {exc}"
    shown = "\n".join(f"  {line}" for line in printed.splitlines()) or "  (nothing)"
    return f"\nCleanup {shlex.join(argv)} {ended}; it printed:\n{shown}"


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in COMMANDS:
        print("usage: commit <message> | commit-main <message> | merge <lane> | close <lane>", file=sys.stderr)
        return 2
    command, word = argv
    try:
        if command == "commit":
            print(commit(word))
        elif command == "commit-main":
            print(commit_main(word))
        elif command == "merge":
            print(merge(word))
        else:
            print(close(word))
    except Refused as exc:
        print(f"CohortGit {command} did not complete: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
