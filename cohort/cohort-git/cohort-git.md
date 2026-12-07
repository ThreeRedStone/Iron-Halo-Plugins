---
name: CohortGit
description: "Land a lane's work with git. In a lane: `commit <message>` stages everything in the lane's worktree and commits it on the lane's branch. In a session that joined no lane: `commit-main <message>` stages everything in the worktree the session runs in, main or linked but never a lane's, other sessions' edits included, and commits it on the branch checked out there; it never pushes. In the session that launched a lane: `merge <lane>` merges the lane's branch into this checkout's branch as a merge commit, and `close <lane>` removes a finished lane's worktree, branch and mailbox, then runs the `close` command the cohort plugin's `cohort.toml` sets, if any, such as a cleanup of the lane's container images, and adds what it printed to the answer; a cleanup that fails, times out or is misconfigured is reported and never refuses or undoes the close. Each refuses, changing nothing, a caller it does not belong to; merge and close also refuse a lane that is working, asking, waiting or unknown, or has uncommitted changes, close one with commits the checkout lacks, and merge one git predicts would conflict. A refusal says why and what to run instead. Needs the cohort plugin in the calling session."
args: "`commit <message>` | `commit-main <message>` | `merge <lane>` | `close <lane>`; the message is one element. Example: [\"commit\", \"Fix the tracker's close on a linked worktree\"]."
run: cohort-git/run.py
timeout: 1200
---

# CohortGit

The git writes a lane needs, kept out of the cohort plugin so they run only where the operator installed and allowed this tool.

## Install

Copy this folder into un_home's `.un/tools/`, keeping `run.py` executable, and allow it in un_home's `.un/permissions.toml`:

```sh
cp -r <cohort plugin>/cohort-git ~/.local/share/un/.un/tools/cohort-git
```

```toml
allow = [
    "Tool(CohortGit)",
]
```

Never copy it into a project's `.un/tools/`, which agent sessions can write. See the plugin's `README.md` for what each subcommand refuses.
