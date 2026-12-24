# Roadmap

orch plans its own development with orch. The plan lives in [`planning/plans/orch.yaml`](planning/plans/orch.yaml); the gantt chart (planned vs actual) is rendered in [`planning/plans/orch.md`](planning/plans/orch.md), and locally with

```powershell
uv run orch --config planning/orch.yaml progress orch
uv run orch --config planning/orch.yaml tui        # press g for the gantt view
```

Dates are targets, not promises.

## Next: TUI polish

Richer status animations, agent trend charts, server heartbeat, a compact Settings form, clickable key hints, the tray focusing an already open TUI, and a project map that doubles as a guided tour of the settings.

## Next: review packs and a replaceable reviewer

- **Review pack**: every reviewer, whether agent or person, gets the same document with the task, rules, results and diff. orch records what was given.
- **Open issues**: a passing review can leave notes for later tasks, and those tasks receive them.
- **Replaceable reviewer**: run reviews with any worker profile that can work read-only, starting with Codex. Claude Code stays the default.

## Done since 0.2.1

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

- **MCP server**: L1 operations as MCP tools for planner agents; approve and merge are never exposed.

## Not planned yet

- Linux and macOS support (untested today).
- Pushing branches and opening pull requests automatically (merging stays local and human).
- Workers beyond Codex CLI, Antigravity CLI, and the experimental Claude Code adapter.
