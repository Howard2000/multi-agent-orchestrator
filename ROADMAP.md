# Roadmap

orch plans its own development with orch. The plan lives in [`planning/plans/orch.yaml`](planning/plans/orch.yaml); the gantt chart (planned vs actual) is rendered in [`planning/plans/orch.md`](planning/plans/orch.md), and locally with

```powershell
uv run orch --config planning/orch.yaml progress orch
uv run orch --config planning/orch.yaml tui        # press g for the gantt view
```

Dates are targets, not promises.

## Next: real projects

orch has mostly developed itself so far. This milestone removes what gets in the way of other projects ([design](docs/real-projects.md)), and ends with a trial on one.

- **Prepare commands**: install a project's dependencies in every worktree. A worker's change to them waits for a person.
- **Less repeated work**: do not run checks again on content that already passed them, except for the last merge of a milestone. Long checks run on request, and an unstable check may run twice and is marked.
- **Autopilot that explains itself**: check workers and the starting point before a run, and say why a run stopped and what to do.
- **Limited recovery**: wait out temporary reviewer errors, and restart a run whose process died, once.
- **Fewer arbitrary limits**: keep principles, shared resources and runaway guards. A stuck task no longer stops independent ones.

## Done since 0.2.1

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
