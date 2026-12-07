# Changelog

## Unreleased

### Features
- cohort, a copy of the lanes plugin under its own names (`Cohort`, `CohortReport`, `/cohort join`, `UN_COHORT`, `CohortMessage`, `cohort:lane`, the `CohortGit` drop-in) and its own `un-cohort` mailbox, runs beside lanes in one session; a session joined to a lane of lanes is refused a cohort join (plan 537).
- cohort reaches the REPL only through `repl:open`, `repl:start` and `repl:settle`: its questions show in the REPL's menu while a REPL runs the joined session, a launcher's answer ends that menu through `repl:settle`, and each nudge is started through `repl:start`, kept and retried while the REPL is busy, and dropped once its question closes (plan 537).
- A lane takes each task itself, acking it under its own inbox lock before starting it through `repl:start` with a `source` naming the task, its `at` and the launching session; a start refused busy or closed writes `released` for a later pass, any other refusal records the task `refused` with the REPL's reason, and a waiting task starts on the lane's `ReplIdle` (plan 537).
- A task's end report comes from the event that ends its line: a model-turn task's `TurnEnd` on the lane's own session, a `/workflows:<name>` task's `WorkflowEnd` naming it on that session; a fork's `TurnEnd` and a `Workflow` tool call's `WorkflowEnd` end nothing (plan 537).
- cohort holds each session by its id and reads only the protocol view's fields: a fork counts as its root by its `<root id>-` prefix, and a lane stays joined across `/new` and `/resume`, followed at the REPL's next `ReplIdle` (plan 538).
- `/use-cohort <work>` runs a model turn tasking a cohort lane per piece of work through the Cohort tool, listed in `/help` while cohort is enabled (plan 538).
- cohort runs out of process from its own environment when `un plugins add` gives it a `[plugins.cohort]` entry, speaking un's plugin protocol, and in un's process without one; a launched lane joins from `UN_COHORT`, is tasked and answered, and its end report reaches the launcher, and `CohortGit`'s `cohort:lane` is answered (plan 507a, issue 983).
- Out of process, `CohortReport` is offered by un only to the joined session and its forks and follows the join across `/new` and `/resume`, and `cohort.toml` is read from the bundle `un plugins add` was given when that bundle holds one (plan 507a, issue 983).
- A task's end report is written just after `TurnEnd` or `WorkflowEnd` returns, on a thread of its own, and the lane takes its next task only once that report is written (plan 507a, issue 983).
- Out of process, a cohort process `/reload` starts after the last one stopped takes up the REPL's session at its next `ReplIdle` or `TurnStart`: a lane joined through `UN_COHORT`, or one whose `lane.json` records this un process and the session, is joined again without `/cohort join`, its open questions withdrawn and `CohortReport` offered again (a lane `UN_COHORT` names with no readable `lane.json` is reported), and a launcher hears its lanes again; `lane.json` records un's process, the joined session and the approver it had before joining (plan 547, issue 983).
- `/cohort take <name>` takes a lane launched from the session's worktree over, as the `Cohort` tool's `take` does, answering `took lane <name>` or `not taken: <reason>` (plan 547, issue 983).

### Fixes
- cohort hooks `ReplOpen`, `ReplIdle` and `WorkflowEnd` unconditionally, in process and in its out-of-process `initialize` answer, which no longer asks un for `EVENTS`; with the REPL or workflows plugin disabled un removes those hooks at launch with a note, where cohort used to leave them out silently (plan 553, issue 1213).
- A nudge kept for a launcher whose REPL was busy is dropped once another session takes the lane over, so the old launcher is never nudged for it; one kept across `/new` waits for a `/resume` back to the launcher (plan 547, issue 983).

### Other changes
- The README names the plugin's integration entry as its `[<name>]` table in `.un/plugins.toml`, and says that installed in un's own environment as well, it runs in process (plan 550, issue 1229).
