# cohort

A ün session drives ün REPLs running in other git worktrees of the same checkout, as the lanes plugin does, and reaches each REPL only through the REPL's public services: `repl:start` runs a line, `repl:open` says whether a REPL with a screen runs a session and would take a line now, and `repl:settle` ends an open AskUser menu. It learns how a task's run ended from the structured events `TurnEnd` and `WorkflowEnd`, never from text drawn on the screen. Each of those REPLs is a lane: the session that launches it (its launcher) gives it tasks, sees its stage, and answers its questions; a lane may launch lanes of its own.

cohort is a copy of the lanes plugin under its own names, kept apart so the two run side by side until lanes is retired. What lanes' `README.md` says of lanes holds for cohort under these names, except where this file says otherwise:

| lanes | cohort |
| --- | --- |
| `Lanes`, `LaneReport` tools | `Cohort`, `CohortReport` |
| `/lane join <lane>`, `UN_LANE` | `/cohort join <lane>`, `UN_COHORT` |
| `LaneMessage` event | `CohortMessage` |
| `ask:lane`, `approval:lane`, approver `lane` | `ask:cohort`, `approval:cohort`, approver `cohort` |
| `lanes:lane` request, `LaneGit` drop-in in `lane-git/` | `cohort:lane`, `CohortGit` in `cohort-git/` |
| `lanes.toml`, mailbox `<common dir>/un-lanes/`, log `.scratch/lanes/` | `cohort.toml`, `<common dir>/un-cohort/`, `.scratch/cohort/` |
| turn note `lanes: B working` | `cohort: B working` |

The member of a cohort is still called a lane: the tool's `lane` field, `lane_text`, `lane.json`.

## Install

```sh
python /path/to/aftermarket/plugins/cohort/install.py <project>
```

`install.py` copies this folder into the runtime, pins it, runs `pixi install`, then enables `cohort` in the project. It needs the stock REPL, which offers the three services and the `ReplOpen` and `ReplIdle` events.

## Configure

`cohort.toml`, beside the installed `un_cohort.py`, or for cohort running out of process the one in the bundle `un plugins add` was given (see Running out of process), takes lanes' three keys, `launch`, `keep_env` and `close`, read as lanes' `README.md` describes them, with `UN_COHORT=<lane>` set by the launch command. Its example names the worktree and branch `cohort-<name>`, so a cohort lane never collides with a lanes lane's `lane-<name>`.

## Running out of process

With a `[cohort]` integration entry in `.un/plugins.toml`, written by `un plugins add <bundle> --environment <env>` and enabled with `un plugins enable cohort`, and no install of cohort in un's own environment, cohort runs in a process of its own from that environment, speaking un's plugin protocol; installed in un's environment, as `install.py` leaves it, it runs in the REPL's process whether or not it has an entry. Out of process it reads `cohort.toml` from the bundle, the folder un starts it in, when the bundle holds one, else the copy beside its module in the environment; point `un plugins add` at the folder holding the `cohort.toml` you set, and its `launch`, `keep_env` and `close` carry over. `UN_COHORT` is read through un, whose environment the REPL was started with. `CohortReport` is offered by un only to the joined session and its forks, and follows the join to a new id after `/new` or `/resume`. A task's end report is written just after `TurnEnd` or `WorkflowEnd` returns, and the lane takes its next task only once that report is written.

`/reload` starts a cohort process that has stopped and leaves a running one as it is. A restarted process takes up the REPL's session at its next empty prompt or turn, with no `/cohort join`: a lane joined through `UN_COHORT`, or one whose `lane.json` records this un process and the session's id, is joined again with the questions it left open withdrawn, and a launcher hears its lanes again. A task running when the process stopped gets no end report, since the new process never sees it end; have the lane call `CohortReport` with `failed` or `dropped` for it.

## With lanes in the same session

Both plugins load in one session, each with its own tools, events and mailbox folder, and neither reads the other's records. A session already joined to a lane of lanes (its approver `lane`) is refused a cohort join, naming that approver, since both would answer its questions and approvals.

## Tasks

A joined lane takes a task itself, one at a time, while `repl:open` says its REPL would take a line: under its own lock on the inbox, the same lock a cancel takes, it acks the oldest task neither taken, refused nor cancelled, then starts it through `repl:start` with a `source` naming the task's id, its `at` and the launching session, which the REPL records on the `started` row of the lane's session record. Then:

- started: it reports `progress`;
- refused `busy` or `closed`: it writes `released`, under the same lock, and a later pass takes the task again;
- refused `unrunnable` (blank, or a slash command other than a `.un/commands` prompt command or a `/workflows:` entry): it records the task `refused` with the REPL's reason, which reads as lanes' refusal of the same line.

So a cancel and a take never both win: `cancel` answers `cancelled` and the task never runs, or `already_taken` and it runs. A task whose ack is followed by `released` is waiting again, so `queued` lists it and `cancel` withdraws it. A lane restarted after the ack never runs the task, and one restarted before it does.

The lane takes a task on each pass of its watcher, every second, and at once on its REPL's `ReplIdle`, which the REPL fires when its prompt is up and empty, as after a turn or a workflow ends.

## End reports

The lane writes lanes' end report from the event that ends the task's line, unless a report without a task id, the lane's own, was written after the take:

- a model-turn task (plain text or a prompt command): `ready`, or `dropped` when interrupted, at the `TurnEnd` of the lane's own session; a forked session's `TurnEnd`, a subagent's or a workflow agent's, ends nothing;
- a `/workflows:<name>` task: at the `WorkflowEnd` naming that workflow on the lane's own session, `dropped` when interrupted, `failed` when it raised or exited non-zero, else `ready`. A `WorkflowEnd` from a `Workflow` tool call inside a model-turn task ends nothing, so that task is reported once, at its own `TurnEnd`.

## Questions, answers and nudges

A lane's AskUser question shows in its REPL's menu while `repl:open` says a REPL runs the joined session, and goes through the mailbox as in lanes. The launcher's answer ends the lane's menu through `repl:settle`.

A launcher's REPL is nudged with lanes' lines, naming the Cohort tool, each started through `repl:start` while `repl:open` says the REPL is open. A nudge refused `busy` or `closed` is kept and tried again on each receiver pass and on the REPL's `ReplIdle`, and dropped once its question is answered or withdrawn, its report was told, or another session took the lane over.

## Taking a lane over

A session that is not a lane takes over a lane launched from its own worktree, whether the session that launched it is open or closed: the operator with `/cohort take <name>`, which answers `took lane <name>` or `not taken: <reason>`, or the model with the `Cohort` tool's `take` action. `launch.json` then records the taking session, which alone is nudged for the lane's open questions and end reports not yet told, and alone may task and answer it.

## Sessions

cohort keeps every session it is handed by its id: the joined lane, the sessions that launched lanes, the session a task runs in, and the session a kept nudge is for. It compares sessions only by id and reads only the fields the plugin protocol's session view carries, so the same code runs on views out of process. A workflow or subagent forked from a session, its id `<parent id>-<suffix>`, counts as that session: as the joined lane, its questions go through the mailbox and its `CohortReport` is the lane's report, and as a launcher, it records and matches its root's id. When `/new` or `/resume` gives the REPL's session another id, the REPL's next `ReplIdle` reports it and cohort moves the join, the running task and the kept nudges to the new id, so a lane stays joined.

## `/use-cohort`

`/use-cohort <work>` runs a model turn telling the session to use the Cohort tool to launch a cohort lane for each piece of work and task it, as `/use-lane` does with the Lanes tool. It is listed in `/help` and exists only while cohort is enabled.

## CohortGit

`cohort-git/` is lanes' `LaneGit` under cohort's names, acting on the `un-cohort` mailbox and asking the `cohort:lane` request. Install it as lanes' `README.md` installs `LaneGit`, from `cohort-git/` into un_home's `.un/tools/cohort-git`, and allow `Tool(CohortGit)`.

## What it does not do

What lanes' `README.md` lists under "What it does not do" holds for cohort, and also:

- Out of process, a lane joined with `/cohort join` whose REPL then ran `/new` is not joined again by a restarted cohort process; rejoin with `/cohort join <name>`.
- Between `/new` or `/resume` and the REPL's next empty prompt it still knows the session by its old id; the prompt comes back before any line runs.
- A task the lane started before its REPL restarted gets no end report from the new process, which never saw the line end.
