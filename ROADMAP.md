# Roadmap

orch plans its own development with orch. The plan lives in [`planning/plans/orch.yaml`](planning/plans/orch.yaml); the gantt chart (planned vs actual) is rendered in [`planning/plans/orch.md`](planning/plans/orch.md), and locally with

```powershell
uv run orch --config planning/orch.yaml progress orch
uv run orch --config planning/orch.yaml tui        # press g for the gantt view
```

Dates are targets, not promises.

What belongs in orch and what does not is on the first page of [DESIGN.md](DESIGN.md) (Chinese).

## Next: 0.3.0

0.3.0 is complete with these two steps. Nothing else is added to it.

1. **Cross-checks between vendors** ([design](docs/cross-review.md)): what one model wrote, a model of another vendor checks. Code already works this way. Task descriptions get this check before the work starts, and whole milestones before a person accepts them. In three trials on whole milestones, two vendors found 35 problems, and only 3 of them were found by both. Before that, the fixes from the last trial: what a person confirms is exactly what happens, and the installer works with non-ASCII user names (O-058).
2. **Rehearsal**: a small throwaway project in another language, from the installation to an accepted milestone. orch has mostly developed itself so far.

After the release comes the **trial on a real project**. It decides which of the [remaining ideas](docs/real-projects.md) are needed, and which existing features can go.

## Done since 0.2.1

- **Install once, set up by the agent** (O-056, O-038, O-041, O-039, O-040, O-055; [design](docs/onboarding.md)): a one-line installer, short commands in every directory, and `orch upgrade`. An agent proposes the commands of a project, only what a person approved runs, and no file of the project changes. Approvals need a real person at a console, an agent can ask for one in a window, and `orch guide` tells any agent the next step.
- **One stuck task does not stop the others** (O-057).
- **Clean continuation, and notes that do not get lost** (O-054, O-048, O-046): a merge no longer stops because a check process ended a moment early. Rework or an installation that was interrupted continues cleanly and only a limited number of times. A problem that a review leaves for later stays visible until someone closes it (`orch issues`).
- **Changes after an approval are safe**: what a person edits after approving a task is never deleted, and a short network failure no longer stops a run (O-051).
- **Fixes from the first long runs**: the tokens of resumed rounds count once, a resumed run uses the current configuration and budgets, a hanging test no longer counts as passed, and merged branches are cleaned up. A merge is checked before the integration branch moves, and a change that violates the rules needs the approval of a person. Interrupted runs continue without losing or repeating work in more cases.
- **No surprise costs**: orch waits for the next usage window of Codex instead of spending paid credits, unless you allow them.
- **Faster feedback**: orch's own test suite runs in parallel, in 6 minutes instead of 22.
- **Prepare commands**: install a project's dependencies in every worktree. A worker's change to them waits for a person.
- **Less repeated work**: checks do not run again on content that already passed them, except for the last merge of a milestone. Long checks run on request, and an unstable check may run twice and is marked.
- **Autopilot that explains itself**: it checks workers and the starting point before a run, and says why a run stopped and what to do.
- **Limited recovery**: temporary reviewer errors are waited out, and a run whose process died is restarted once.
- **Fewer arbitrary limits**: principles, shared resources and runaway guards stay. A stuck task no longer stops independent ones.
- **TUI polish**: status animations, agent trend charts, server heartbeat, a compact Settings form, clickable key hints, and the tray focusing an already open TUI.
- **Review pack**: every reviewer, whether agent or person, gets the same document with the task, rules, results and diff. orch records what was given.
- **Open issues**: a passing review can leave notes for later tasks, and those tasks receive them.
- **Replaceable reviewer**: run reviews with a Codex or Claude Code profile in read-only mode. `claude -p` stays the default.
- **Worker-neutral events**: turns and commands are logged as `agent_turn` and `agent_event` for every worker. Old logs stay readable without being rewritten.
- **One list of checks**: a project can configure an ordered `checks` list (type checker, linter, tests) with parsers for tsc, ESLint, MSBuild and custom patterns. `build` and `tests` keep working. `orch doctor` probes the checks in the sandbox so that `agent+verify` works with them.
- **Statistics (M4)**: `orch stats` (rejection rate, tokens and wall time per merged task by profile and tag) and `orch rejections` (review rejections classified by the reviewer, recurring lessons appended to standing rules). The first milestone completed end to end by Autopilot and accepted by a human.

## Released

- **0.2.1 (2026-12-14)**: shared-state reads retry transient Windows permission errors; the TUI Autopilot tab tolerates a malformed plan in one project.

### 0.2.0 (2026-12-11)

| Milestone | What | Why |
|---|---|---|
| **Quota resume** (done) | When the worker's usage window is exhausted, pause the task (not fail it), stop starting new ones on that worker, and resume the same session when the window refreshes. | Long runs should survive quota limits without a human. |
| **Tray and notifications** (done) | Tray icon with the "needs me" count; Windows notifications for review, approval, failures and dead drivers; open the TUI from the tray. | You should not have to watch a terminal. |
| **Antigravity integration** (done) | `orch setup-agy` installs the `orch-workflow` skill and fail-closed `PreToolUse` guard for Antigravity planners; `type: antigravity` runs headless `agy` CLI turns with per-step tokens and sandbox enforcement. | Use Antigravity as either the planner/reviewer or a worker alongside Codex. |
| **Autopilot** (done) | `orch autopilot start <project> --goal <milestone>`: orch drives a headless Claude Code planner that writes specs and reviews diffs, merges reviewed tasks **only into an integration branch** created for the milestone, runs the full build and tests after every merge (reverting and pausing on failure), and stops on budgets, repeated failures, audit violations or conflicts. A human reviews the milestone in the TUI Autopilot tab or `orch autopilot show`, then merges the integration branch into `main` with `orch autopilot accept`. | Unattended progress towards a goal, with `main` still changed only by a human. |

## Later

- **Adapters that describe themselves**: capabilities, models and effort levels come from each agent's adapter, so that a new agent needs no change in the core.
- **Rules per task, as far as the trial shows a need**: writable paths, named resources, questions to a person, a limit on work waiting for a person.
- **MCP server**: L1 operations as MCP tools for planner agents; approve and merge are never exposed.

## Not planned yet

- A project map as a guided tour of the settings (shelved).
- Linux and macOS support (untested today).
- Pushing branches and opening pull requests automatically (merging stays local and human).
- Workers beyond Codex CLI, Antigravity CLI, and the experimental Claude Code adapter.
