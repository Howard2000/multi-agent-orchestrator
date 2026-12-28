# Changelog

## Unreleased

**Windows installation**

- Install the release wheel with `scripts/install.ps1` and use `orch` from any directory. Run `orch upgrade` to check for a newer release and replace an idle uv tool installation.
- `orch setup` installs per-user Claude Code and Codex skills and a Claude approval guard. Run `orch setup --remove` before `uv tool uninstall orch`. Removal preserves edited skills, unrelated settings and task records.

**Breaking change for scripts**

- `--yes` now requires explicit opt-in with `approvals: {allow_yes: true}`. This affects `approve`, `merge`, `autopilot start|resume|accept` and `project add|new`. Interactive confirmation requires a console for both input and the prompt. Autopilot start and resume now ask for the milestone ID and show current budgets, including changes on resume.
- Agents can use `orch request-approval` to open a terminal for the person and wait for the decision.

**Project setup approval**

- `orch guide` shows the next setup or review step for the current checkout, with `--json` for agents. It uses the latest doctor report for matching settings and accepts successful host checks when sandbox checks fail. Both `init` and `propose` print the guide.
- Register a checkout with `orch init` and let an agent stage commands with `orch propose FILE`. Review them in project Settings or with `orch approve --setup demo`. Agents can open a confirmation window with `orch request-approval setup demo`.
- Existing home projects need a first approval before tasks or builds run. Hand edits to commands, the repository path, sandbox, isolation or audit rules require another review. Other configuration files keep their previous behavior.

**Configuration changes**
- `orch project add demo --repo .` creates a home configuration when none exists. Use `ORCH_HOME` to override `~/.orch`. Registered repositories can no longer override that configuration just by adding a local `orch.yaml`.
- Run `orch` for an overview. Commands such as `orch progress` and `orch autopilot start --goal M1` recognize the repository across Git worktrees. Scheduling skips waiting tasks belonging to other projects or repositories.
- Profiles can omit `model` and `effort` to use worker defaults. Codex now gets `--json` automatically for session tracking and usage reporting.
- On Windows, orch now finds bare program names such as `npm` and `codex` using `PATH` and `PATHEXT`. It searches only absolute `PATH` entries, even when one is the current directory. `orch doctor` shows the selected worker path and other matches. A check that runs `python` now uses the interpreter on `PATH`. Windows previously also searched the directory of the Python running orch. Use `{python}` to select that interpreter explicitly.
- orch no longer uses Codex credits unless you set `use_credits: true` for the worker. This protection depends on Codex reporting its usage windows. Checks during a turn run every two minutes. If quota is unreadable, orch continues and warns in `orch doctor` and at Autopilot start or resume.
- Tests in `tests` now fail on timeout by default, just like `checks`. For programs that never exit on their own, set `timeout_is_pass: true` explicitly. This applies to existing configurations too.
- By default, orch deletes standalone task branches after merging into the recorded base, including a custom base. Tasks merged into a registered integration branch by a person or by Autopilot keep their branches until acceptance. At acceptance, orch also removes the integration branch if no unfinished task needs it. Set `delete_branch_after_merge: false` to keep all branches.
  默认情况下，独立任务合入其记录的基准分支（包括自定义分支）后，orch 会删除任务分支。人工或 Autopilot 合入已登记集成分支的任务会保留分支，直到里程碑验收。验收时，如无未完成的任务依赖该集成分支，orch 也会删除它。设置 `delete_branch_after_merge: false` 可保留所有分支。

**Task limits and reviews**
- Recovery errors no longer block unrelated tasks. If an installer cannot be stopped or identified, the task fails with `process_left` without using a retry. Check the listed PIDs and end any remaining installer processes before reopening. The next attempt still checks for files the installer changed.
- Review notes now stay visible in handoff and milestone acceptance until a merged recipient answers them with `--carried` or someone runs `orch issues close`. Use `orch issues <project> --all` to see who closed each issue and why. Passing reviews can leave 20 notes of up to 2000 characters each.
- Review requests survive interruptions and use the configured driver recovery limit. Reopening a task delivers outstanding comments until a worker turn succeeds.
- If an interrupted dependency installation changed a task checkout, inspect the reported paths before reopening. Reopening accepts the current files. Integration resumes after you remove any reported files left by the installer.
- Resumed Codex rounds now count only the tokens used since the previous round. Reported token counts are lower, so the same configured token budget allows more work. `orch stats` also corrects historical counts without changing saved task totals.
- Default limits are now 50 changed files and 120 minutes per worker turn. Per-task token and time limits default to `null` (unlimited). Waiting for a project test lock no longer consumes task time.
- Review packs flag files outside `files_hint` and changes to line endings. Workers receive review comments in full. Only headless reviewers are subject to the review round limit.
- Headless reviews retain the verdict and log warnings for unknown or missing rejection categories, unusable lessons and invalid or surplus issues. Passing reviews can carry up to 20 issues of 2,000 characters each.
- Profile settings suggest known effort levels and accept new worker-specific names.

**Autopilot**
- Autopilot now recommends raising the configured budget and resuming after a budget stop. Finished milestones omit parked tasks from the explanation, and audit findings come from the current round.
- A merge now succeeds when its check process exits during cleanup. If any process in the tree is still running after five seconds, Autopilot reports its PID and keeps the integration checkout blocked.
- Merges respect `orch approve --keep-worktree` and warn when they keep a worktree with changes made after approval.
- Before installing dependencies, Autopilot checks approved commits against the current `prepare` inputs and sets aside tasks with unapproved changes.
- Autopilot retries temporary DNS and host reachability failures reported by Claude.
- Passing review grants no exceptions. Autopilot checks the merged paths and each installer's inputs before installation. Only a person can permit the findings shown at approval. Resume to check and merge the approved commit. If new findings appear after approval, review them and use `orch merge`.
- Submissions now appear in the queue with their full history. Autopilot counts each submission once after interruption and recovers dead drivers and interrupted review passes even without a server.
- The server picks up changes to `autopilot.auto_restart` on the next scan. An invalid configuration or a changed `server.data_dir` blocks automatic restarts.
- Planner and reviewer retries respect the remaining budget. With a cost limit, an unpriced call stops the run. A manual resume resets the quota wait allowance except for time still reserved by an active quota wait.
- Autopilot checks each merge before advancing the integration branch. Resume finishes interrupted publications and restores the checkout. A milestone completes only after its current tip passes the current checks in that checkout.
- Acceptance includes manual merges, omits merges no longer in the branch, and warns about unchecked tips. Resume interrupted integrations before accepting even a partial milestone.
- The TUI reloads configuration before start, resume and acceptance. Manual resume applies current budgets and records changes while preserving usage. Automatic restart keeps saved budgets.
- Autopilot recognizes tasks already merged into the integration branch's history. Accepted milestones remain available in `orch autopilot show` after branch cleanup.
- Drafted tasks leave the full test suite and project checks to the orchestrator.
- Autopilot parks tasks that need attention and continues with independent work. Status, the TUI and acceptance show the reasons. The tray notifies once per parked task and again when the run ends.
- New runs default to three parked tasks before stopping, excluding abandoned tasks, and no task count limit. A task that passes checks over its own token budget still gets reviewed. Run budgets still apply.
- Autopilot retries temporary planner and reviewer failures within the configured limits. Status, the TUI and the web API show the reason and deadline during a wait.
- The server can restart a run whose process exited unexpectedly. The default allows one attempt between merges. Set `autopilot.auto_restart` to `0` to disable it.
- Closing the server cancels an automatic restart during lock waits or preflight without spending an attempt. Autopilot explains why a run cannot restart and excludes closed milestones from dead runs.
- When a quota reset plus its margin has passed, Autopilot retries immediately once. Repeated stale resets use the default wait within the total quota wait limit.
- Start and resume check the required programs and worker sandboxes before launching. Autopilot verifies the integration branch before selecting a task and reuses a matching verification record when available.
- `orch autopilot status` and the TUI explain stopped and dead runs, point to the relevant log, and suggest commands. Human-only commands are marked. JSON status includes an `explanation` for these runs.

**Checks**
- For projects with `prepare`, `orch doctor` and Autopilot preflight check for Git's global `--attr-source` option (introduced in Git 2.41).
- The TUI marks the check phase as skipped when no checks apply to the task and labels results from the integration branch.
- Set `run: requested` to run a check only when a task names it in acceptance. Integration and doctor skip these checks.
- Set `retry: 1` on a check to retry a failure once, except on timeout or abort. A pass on retry appears as `passed (flaky)` and cannot produce a reusable verification record. Run `orch stats --checks` for counts by project and check.

**Verification records**
- Autopilot can skip repeated preparation and checks when a merge matches a Git tree verified on this machine within 24 hours with the same checks and preparation inputs. The last merge of each milestone always runs in full. `orch autopilot show` and the acceptance screen identify reused results and warn if the latest merge reused one.

**Worktree dependencies**
- Configure `prepare` commands and their inputs for tasks, integration verification and doctor. A worker's input changes require human approval with `orch approve <id> --dependencies` before installation.

**Review packs**
- Set `roles.reviewer.profile` to review with a read-only Codex or Claude Code profile. Reports flag reviews by the same worker and model. A reviewer that changes the worktree invalidates the checks and fails the task. Autopilot stops on reviewer quota exhaustion and retries the review on resume.
- A passing review can leave up to 10 notes for later tasks with `orch review <id> --pass --open-issues FILE` or the planner's `open_issues` field. Each note has `text` and an optional `for` task id. After merge, notes reach the named task or, by default, direct dependents. The spec writer, worker and reviewer receive them. `orch progress` warns about unknown targets.
- Run `orch pack <id> --for review` to print the same Markdown document the planner receives. It includes the task, project rules, current validation results, prior review comments and changes. Use `--author-summary` to include the worker's statement.
- Large patches omit whole files and list their sizes. Each new pack is saved under the task's `packs/` directory and recorded in a `pack` event with its SHA-256 digest.

**Checks and neutral events**
- A project can configure an ordered `checks` list instead of `build` and `tests`, with parsers for MSBuild, tsc, ESLint JSON and custom regular expressions. Checks run in order and stop at the first failure. `build` and `tests` keep working.
- Acceptance items of the form `check: <name>` must name a configured check; the report shows whether each one passed.
- `orch doctor` probes the checks in the sandbox (`sandbox_checks`), so `validation: auto` can choose `agent+verify` for these projects.
- **Changed for API clients**: events are now `agent_turn`, `agent_event` and `check` instead of `codex`, `codex_event`, `build` and `test`; the state `checking` replaces `building` and `testing`; failure reasons are `worker_failed` and `worker_timeout`. Old logs are read under the new names and are not rewritten. Restart a running server after upgrading.
- Changed: verification after a merge into an integration branch stops at the first failed test instead of running the rest.
- Reopening a task after a merge conflict or failed integration check now restores its changes as uncommitted files. Verification runs without a false `HEAD moved` warning, and you can approve fixes with a fresh patch.

**Statistics (M4)**: the first milestone completed end to end by Autopilot.
- `orch stats [--project] [--since] [--by profile|tag|profile,tag] [--json]`: tasks, merged, rejection rate, tokens, wall time and Codex turns per merged task, derived from the event logs only.
- Review rejections can carry categories and a lesson: `orch review --request-changes FILE --category tests,scope --lesson "..."`; the headless planner fills them in its reviews.
- `orch rejections PROJECT [--since] [--min-tasks N] [--json] [--append-rules]`: recurring rejection categories and suggested standing rules; `--append-rules` appends new lessons under `## Learned from reviews` in the project's standing rules file.
- Fixed: `orch stats` and `orch rejections` skip tasks with unreadable metadata and name them in a warning on stderr, instead of failing; `uncategorized` rejections are never marked recurring or turned into suggested rules.

**TUI and tray**
- Status lights show the phase: braille dots fill from the bottom up (prepare, code, build/verify, test; fixing in orange); tasks that need you blink; queued tasks breathe; `⧗` for a quota pause; rotating arrows while a dead driver is recovered. `v` toggles animation; `tui.glyphs: ascii` for fonts without braille.
- The Overview starts with a live phase strip (`prepare ✓ ── code ● ── build ○ …`, round and fix count).
- The selected row is marked by an accent bar and keeps its colours.
- The tray brings an already open TUI to the front instead of opening another, and task items jump to that task.
- `orch server restart` and **Restart server** in the tray restart the server with its current settings; task drivers and autopilot runs keep running.

## 0.2.1

- Fixed: on Windows, reading task metadata (and other shared state files: autopilot run state, integration registry, quota blocks, notification state, TUI preferences, `server.json`, `orch.yaml`) could fail with a permission error while another process was replacing the file. Reads now retry briefly.
- Fixed: one project with a malformed plan file or an unreadable integration registry no longer blanks the TUI Autopilot tab; that project shows an error row (or a warning on its runs) and the others are listed as usual. The acceptance view reports a malformed plan as HTTP 422.

## 0.2.0

**Autopilot (milestone runs)**
- Run a planned milestone with `orch autopilot start|resume|status|stop|show|accept`.
- Draft task specs and review changes with the headless Claude Code planner using `orch planner spec|review`.
- Autopilot merges reviewed tasks only into a registered integration branch (`dev/<milestone>` by default), runs the configured build and tests after each merge, and reverts the merge if verification fails.
- Bound runs by task count, worker and planner tokens, optional planner cost, and failed-task count. Autopilot also stops for blocked dependencies, audit violations, review limits, planner errors, merge conflicts, failed verification, or a stop request.
- Press `u` for the TUI Autopilot tab to watch progress and budgets. The acceptance view shows tasks, commits, the diffstat, and readiness to merge.
- Starting, resuming, and accepting a milestone require a human. The Claude Code and Antigravity hooks block these commands, with additional deny rules for Claude Code. Only a human merges into the base branch.

**Quota windows**
- Codex and Antigravity tasks pause when the worker's usage window is exhausted and reuse their existing session when the window resets. The scheduler holds new tasks for that worker during the pause.
- Built-in patterns recognize worker errors such as usage limits, exhausted quota, and HTTP 429. Add regexes with `workers.<name>.quota_patterns` and toggle built-ins with `workers.<name>.quota_builtin_patterns`.
- Use `orch quota` to list active blocks or `orch quota --clear <worker>` to clear one.

**Tray and notifications**
- The `orch[app]` extra adds a tray icon in the server process with the “needs me” count and an **Open TUI** menu item.
- Windows notifications cover tasks awaiting review or approval, failed tasks, dead drivers, quota blocks, and stopped or completed Autopilot runs.

**Antigravity**
- `orch setup-agy` installs the workflow skill and a fail-closed guard for Antigravity planners.
- Configure a worker with `type: antigravity` to run coding turns through the headless Antigravity CLI.

**Reliability and tooling**
- File locks protect task metadata updates and event logs when multiple processes write concurrently.
- CI runs Ruff and mypy, and `scripts/lint.py` provides a local Ruff runner.
- Use `pytest -m "not slow"` to skip tests marked `slow`.

**Upgrading**
- Existing configurations need no migration.
- `orch server start` and `orch server run` show the tray by default when its dependencies are installed. Use `--headless` or set `server.tray: false` for headless operation.
- Rerun `orch setup-claude` or `orch setup-agy` in projects that use those integrations to refresh the workflow and guard settings.

## 0.1.1

- Per-worker environment variables in the worker config (`workers.<name>.env`, e.g. `CODEX_HOME`), merged case-insensitively under the call environment.
- Fixed: `examples/toy/orch.yaml` was missing from 0.1.0 (a `.gitignore` pattern for the root config also matched it), so the toy quick start had no config.
- CI on Windows with Node.js 24 actions; failing tests are reported as annotations.

## 0.1.0 — first public release

**Task loop**
- Task specs as Markdown with YAML front matter; profiles and tag-based routing with an escalation ladder.
- One git worktree and branch per task; Codex runs in the `workspace-write` sandbox with prompts on stdin.
- Build and test commands from configuration only, run outside the sandbox; deduplicated errors fed back to the same Codex session (`fixing`), or validation by the agent with orchestrator re-verification (`agent+verify`), chosen per project by `orch doctor`.
- Audits each round (HEAD movement, forbidden paths, changed-file limit, kill-by-name warnings).
- Review loop for the planner: `submit`, `wait`, `report`, `diff`, `review --pass/--request-changes`, `reopen` (optionally with another profile), `abort`.
- Human-only `approve` (optionally `--merge`) and `merge`; the `approved` state for "approved, not merged yet"; manual merges detected automatically. Per-task base branch, merge method (merge-commit, squash, rebase, ff-only), branch-name template, merging into a base checked out in another worktree.

**Reliability**
- Dead drivers detected and recovered once per cycle; worker sessions persisted as soon as they start.
- "Model at capacity" turns ended early and retried with backoff; zero-token sandbox preflight and per-file sandbox write probe in `doctor`.
- No visible console windows for background processes.

**Planning and visibility**
- Plans, progress, handoff notes and gantt export (Mermaid, CSV for generic tools and Jira, JSON).
- `orch server`: optional single-instance background server with scheduling, a loopback JSON API (`/api/v1`) with token-protected L1 writes, SSE, and logon autostart.
- `orch tui`: Tasks (lights, filters, Overview/Timeline/Diff/Log/Report/Events), Gantt, Agents (workers, sessions, process trees, slots) and Settings (comment-preserving config editing, doctor, add-project wizard).
- `orch project add|new` and `orch setup-claude` (skill, permissions and approve/merge guard for Claude Code).
