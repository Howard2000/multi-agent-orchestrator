# orch

**Coding agents from different vendors, working together: agents submit work, orch verifies the evidence, people decide.**

[中文说明](README.zh-CN.md) · [Design (Chinese)](DESIGN.md) · [Changelog](CHANGELOG.md)

`orch` lets a planning agent (Claude Code) hand code changes to a coding agent (OpenAI Codex CLI) and get them back **isolated, built, tested, audited and ready for human review** — without the planner spending tokens on compile errors. Only a human can merge changes into the base branch.

```
 you ──► Claude Code (planner/reviewer) ──orch CLI──► orch (deterministic)
                                                        │  queue · state machine · worktrees · audit · events
                                                        ▼
                                          driver per task ──► Codex worker
                                                        │      in its own git worktree + workspace-write sandbox
                                                        ▼
                                  build/test from config ──► errors fed back to the same Codex session
                                                        ▼
                                  awaiting_review ──► Claude reviews (pass / request changes)
                                                        ▼
                                  awaiting_human ──► YOU approve and merge (CLI or TUI only)
```

## Why

- **Isolation by default.** Every task gets its own git worktree and branch (`orch/<id>`); the worker runs in Codex's `workspace-write` sandbox and never commits.
- **The compile/fix loop costs no planner tokens.** Build and test commands come only from your config and run outside the sandbox; the first N deduplicated errors are fed back to the same Codex session automatically.
- **Every change is audited.** HEAD movement, forbidden paths, maximum changed files and kill-by-name commands are checked each round.
- **Humans control merges into the base branch.** Approve, merge, and milestone acceptance are available only in the CLI and TUI. The HTTP API exposes none of these actions. The Claude Code and Antigravity guards also block agents from starting, resuming, or accepting Autopilot runs.
- **One source of truth.** Each task has an append-only `events.jsonl`; status, reports, the TUI, the gantt chart and statistics are all projections of it.
- **Built for real, flaky environments.** Dead drivers are detected and recovered, "model at capacity" turns are retried, the sandbox is probed before each task, and merges work even when the base branch is checked out in another worktree.

## Status

Version 0.2 — used daily on a real C++/MSBuild code base, but young.

- **Windows 10/11 first.** Linux and macOS are untested.
- Worker: **Codex CLI** (plus **Antigravity CLI** via `type: antigravity`; a Claude Code worker adapter exists but is experimental).
- Planner: designed around **Claude Code** and **Antigravity** (any agent or script that can run the `orch` CLI works).

## Requirements

- Windows 10/11, [Git](https://git-scm.com/) (projects with `prepare` require the global `--attr-source` option, available since Git 2.41), [uv](https://docs.astral.sh/uv/) (provides Python 3.11+)
- [Codex CLI](https://github.com/openai/codex), logged in. A custom wrapper script is supported (`workers.codex.wrapper` or `ORCH_CODEX_WRAPPER`).
- Optional: [Claude Code](https://claude.com/claude-code) as the planner.

With Codex on `PATH`, use `wrapper: codex`. On Windows, orch searches absolute `PATH` entries in order and tries the extensions in `PATHEXT`, so `npm test` can start `npm.cmd`. It searches the current directory only if its absolute path appears in `PATH`. Run `orch doctor demo` to see which worker it selected and any other matches. If installations have different sandbox permissions, set `workers.codex.wrapper` to the full path of the one you use.

## Install once on Windows

Run this in PowerShell 5.1 or later as your normal user. The [installer](scripts/install.ps1) uses the wheel attached to the latest GitHub release. It stops if the release has no wheel. The name `orch` on PyPI belongs to a different project.

```powershell
irm https://raw.githubusercontent.com/Howard2000/multi-agent-orchestrator/main/scripts/install.ps1 | iex
orch --version
```

The script installs uv if missing, uses uv-managed Python 3.14, includes the TUI and tray extras, and adds the tool directory to your PATH. It links to missing prerequisites. Install and sign in to your agents yourself.

For a local wheel or wheel URL, pass `-Source` to the saved script or set `ORCH_INSTALL_SOURCE` before piping it to PowerShell. Use `-DryRun` to preview and `-NoSetup` to defer agent setup.

```powershell
.\scripts\install.ps1 -Source .\dist\orch-0.3.0-py3-none-any.whl -DryRun
orch setup --dry-run
orch setup
```

`orch setup` lists changes and asks before installing a skill in `~/.claude` and `~/.agents` for detected Claude Code and Codex installations. It backs up Claude settings before adding deny rules and a PreToolUse hook. Run it again after installing an agent. Use `--yes` to skip the setup prompt. For Antigravity use the project command `orch setup-agy`.

### Upgrade or remove

Close running orch programs, including the server and TUI. Run `orch upgrade` for the latest release or `orch upgrade --source <wheel-file-or-URL>`. On Windows the upgrade runs in the background. Check `~/.orch/upgrade.log` (under `ORCH_HOME` if set) for the result and repair command. You can also rerun the installer. The next regular orch command updates unchanged skills installed by setup.

Remove agent integrations **before** uninstalling the tool because Claude's hook needs the installed Python environment.

```powershell
orch setup --remove
uv tool uninstall orch
```

Removal uses `setup.json` in the orch home directory to preserve edited skills and unrelated settings. Task records stay in place.

### Install from source for development and the toy example

```powershell
git clone <this repository> orch
cd orch
uv sync              # installs orch with the TUI and the test tools
uv run orch --help
```

`orch[tui]` (the `textual` and `ruamel.yaml` extras) is included by `uv sync`; the core needs only `pyyaml` and `psutil`.

## Quick start (toy project, ~2 minutes)

```powershell
uv run python examples/toy/setup_toy.py                      # creates ~/orch-toy (a tiny repo with a "compiler")
uv run orch --config examples/toy/orch.yaml doctor toy       # probes the sandbox, zero tokens
uv run orch --config examples/toy/orch.yaml run examples/toy/tasks/T-0001.md
uv run orch --config examples/toy/orch.yaml report T-0001
uv run orch --config examples/toy/orch.yaml diff T-0001
```

The task should stop in `awaiting_review`: Codex added a function, the toy "compiler" rejected the first attempt with a rule the agent could not guess, and orch fed the error back until it built. `uv run python examples/toy/probe_toy.py` checks the toy setup without Codex.

## Using it on your project

### Let an agent propose the setup

Run `orch guide` from a checkout, subdirectory or task worktree to see the next step, even before you have a configuration. It reads the current state without changing files or running checks. Use `orch guide --json` for the state, text and supporting fields. Both `init` and `propose` finish by printing the guide.

1. In a Git checkout, run `orch init`. It registers the directory name and detected base branch in `~/.orch/orch.yaml`. Override them with `--name demo --base main`. The planning files go under `~/.orch/projects/demo/`. Nothing is added to the checkout.
2. Ask the agent to write a YAML file outside the checkout and run `orch propose ../demo.yaml`. This validates the settings without running them. A new proposal replaces the pending one.
3. Review **every command** with `orch approve --setup demo` or **Settings → Review proposal** in the TUI. These commands can run **outside the sandbox as you**. Confirm once to save the settings and run doctor on the base branch in a temporary worktree. A failed check leaves the approval in place.

Check `orch guide` again after approval. It needs a full `orch doctor` report for the current settings. A successful host check or build counts even if the sandbox command failed. Worker and sandbox failures get separate repair instructions. If doctor skipped the project's tests, the first task runs them. For projects using `build` and `tests`, a test failure confined to the sandbox does not block readiness. Doctor never tries those tests on the host, so the first task runs them there. Once ready, the guide explains submission, review and how to request a human decision.

Example proposal for a project with npm scripts

```yaml
prepare:
  - {cmd: npm ci, inputs: [package.json, package-lock.json], source: "package-lock.json exists"}
checks:
  - {name: types, cmd: npm run typecheck, source: "package.json scripts.typecheck"}
  - {name: balance, cmd: npm run balance, run: requested, source: "guess: slow simulation"}
forbidden_paths:
  - {path: "vendor/**", source: "README.md says generated"}
decisions:
  - {question: "Run balance every round?", answer: "Only on request."}
```

Give each command and protected path a source. Mark guesses with `guess: reason`. List dependency files under `inputs` so a worker change waits for a person. Without inputs, orch cannot detect these changes. The decisions list is optional. You can also propose `base_branch`, `sandbox`, `artifact_paths` and `max_changed_files`.

Even a project without checks needs approval before submission. For home projects, orch compares the repository path, commands, sandbox, isolation and audit rules with `approved.json` in the planning directory. Projects sharing a planning directory keep separate setup records under `.orch-setup/`, with any existing project-owned files staying in place. After a hand edit, run `orch approve --setup demo` again, even without a proposal. Approving a pending proposal archives it as `proposal-approved.yaml`. Saving a reviewed TUI diff or confirming `project add` or `project new` also approves the projects shown. Other configuration files remain trusted.

If a task stops with `commands_not_approved`, approve the changed settings and run `orch reopen T-1`. A task blocked before its first checkout starts normally. An interrupted task resumes in its previous mode. The server reads the current home configuration for each submission. If a running Autopilot still has older settings after approval, resume the run to load the new ones.

Only a person sets up the `workers` and `planner` programs. They are outside this review and cannot appear in proposals. This safeguard prevents mistakes. A program running as you can deliberately change both the configuration and the approval record.

### Add a project yourself

1. **Add the project** from a Git checkout with `orch` on your PATH.
   ```powershell
   orch project add cpp-app --repo .
   orch progress
   orch
   ```
   Review the proposed build and test commands before saving. With no configuration, orch creates `~/.orch/orch.yaml`, selects Codex if available or Antigravity (`agy`) otherwise, and puts planning files in `~/.orch/projects/cpp-app/`. Set `ORCH_HOME` to move the home configuration and its default data and planning directories. If neither worker is installed, orch prepares a Codex entry and skips the automatic quick doctor check on first setup.

   From a checkout, subdirectory or linked worktree, omit the project name when exactly one project matches. Run `orch` for a short overview or `orch --help` for all commands. Outside a project, `orch` lists configured projects and `orch autopilot status` lists all runs.

   The core install can add the first project to a fresh home file. For subsequent edits, install `orch[tui]`. To edit a separate configuration, use `orch --config my-orch.yaml project add cpp-app --repo .` or the TUI (press `,` then `n`). See [`orch.example.yaml`](orch.example.yaml) for options.
2. **Write a task spec** — a Markdown file with YAML front matter:
   ```markdown
   ---
   id: T-0007
   project: cpp-app
   title: Release the scheduler slot one cycle earlier
   tags: [bugfix]
   base_branch: topic-x        # optional; recorded and locked at submit
   files_hint: [src/engine/Engine.cpp]
   acceptance: [build: pass]
   ---
   ## Background / What to change / What not to touch / Acceptance
   ```
3. **Submit, wait, review**
   ```powershell
   uv run orch submit tasks/T-0007.md
   uv run orch wait T-0007            # blocks until a stop state
   uv run orch report T-0007
   uv run orch diff T-0007
   uv run orch review T-0007 --pass --notes decisions.md      # or --request-changes comments.md
   ```
4. **Approve and merge (human only)** — `orch approve T-0007 --merge`, or press `a` in the TUI. Approving without merging leaves the task `approved`; merge later with `orch merge` (`m` in the TUI) or by hand — orch detects manual merges.

### Follow up on review notes

A passing review can use `--open-issues notes.yaml` to leave up to 20 notes of 2000 characters each. For example, `[{"for":"T-0008","text":"Check parser limits."}]` reaches T-0008 at submission after the source task merges. Omit `for` to reach direct dependents. Notes are quoted data and cannot change rules, checks or limits.

Use `orch review T-0008 --pass --carried answers.json` with a list such as `[{"id":"T-0007#1","status":"open","reason":"Parser changes are outside this task."}]`. Use `resolved` for a fix or `not_applicable` if the problem does not exist or no longer exists. Those answers close the issue when the recipient merges. Unanswered and out-of-scope issues stay open in handoff and milestone acceptance. They never block work.

Run `orch issues demo [--milestone M1] [--all] [--json]` to list issues. Add `--all` to include closure details. People and agents can close an issue immediately with `orch issues close "T-0007#1" --reason "Verified the fix" --by planner`.

For local dependencies, add `prepare: [{cmd: npm ci, inputs: [package.json, package-lock.json]}]` to a project with `isolation: worktree`. List every file that controls installation and ignore generated files in Git. Commands run outside the sandbox in task, integration and doctor worktrees and can run third-party scripts. Each worktree reuses its installation until a command or input changes. If a worker changes an input, review the diff and run `orch approve <id> --dependencies` to install and verify that version. Plain `orch reopen` grants no permission.

### Let Claude Code or Antigravity drive

```powershell
uv run orch --config my-orch.yaml setup-claude D:/src/cpp-app --project cpp-app
# Or for Antigravity (.agents/skills/orch-workflow/SKILL.md + .agents/hooks.json guard):
uv run orch --config my-orch.yaml setup-agy D:/src/cpp-app --project cpp-app
```

These commands install the `orch-workflow` skill and a PreToolUse hook. Claude Code also gets CLI permissions and deny rules. The guards block direct calls to `orch approve`, `orch merge`, `orch autopilot start|resume|accept` and `orch project add|new`. The planner writes specs, submits tasks, waits in the background, and reviews changes for you to approve.

### Confirming an action

Type the task or milestone ID in a terminal, or use the TUI. Project add and new ask a yes/no question because the saved commands can run outside the sandbox. Both input and the prompt must be on a real console. If Git Bash in mintty uses pipes, try Windows Terminal or the TUI. For trusted scripts only, set `approvals: {allow_yes: true}` to enable `--yes` for all these commands. It defaults to false.

An agent can ask for one decision at a time per data directory. For example, it can run one of the following commands.

```sh
orch request-approval setup demo
orch request-approval task T-1 --merge
orch request-approval dependencies T-1
orch request-approval milestone start M1 demo
orch request-approval milestone resume M1 demo
orch request-approval milestone accept M1 demo
```

Omit `--merge` to approve without merging. A new terminal shows orch’s own records. Only an answer there counts. A chat reply grants no approval. The caller receives exit code 0 for success, 3 for refusal or closing the window, 5 for timeout (`--timeout` defaults to 600 seconds), or 2 for an error. After expiry, run the direct command yourself if you still want to proceed. Without a desktop session, orch prints that command.

These checks help prevent mistakes. A program running with your permissions could still edit files or simulate console input.

## Server and TUI

```powershell
uv run orch server start            # optional single-instance background server (127.0.0.1)
uv run orch server autostart enable # start it at logon (Windows Task Scheduler, no admin)
uv run orch tui
```

The server schedules waiting tasks, recovers dead drivers and serves a JSON API (`/api/v1`, L1 writes need the token in `server.json`). Task execution never depends on it.

The TUI has five views. **Tasks** shows a filterable list with status lights and task details (Overview / Timeline / Diff / Log / Report / Events). **Gantt** compares planned and actual progress by milestone. **Agents** shows workers, sessions, tokens, process trees, and slot usage. **Autopilot** shows milestone runs, budgets, and acceptance. **Settings** provides global and project configuration, doctor, and *Add project*. Press `?` for keys.

Use `orch server restart` or **Restart server** in the Windows tray to restart with the current settings without interrupting task drivers or autopilot runs.

Install the Windows tray and notifications with `uv sync --extra app`, then choose **Open TUI** from the server's tray icon. If a TUI for this config is already open, the tray brings its window to the front instead of opening another one.

When a worker runs out of quota, affected tasks pause until the window resets and reuse the existing session if available.

By default, orch waits for Codex usage windows to reset before spending paid credits. It checks before each turn and every two minutes during a turn. Usage can cross the limit between checks. If the experimental Codex query fails, work continues and credits may be spent. Check `orch doctor demo` or the notice at Autopilot start or resume. `orch quota` shows active pauses, window usage, reset times and credits. Add `--json` for both blocks and worker readings. Clearing a block with `orch quota --clear codex` leaves the next check in effect.

Set `workers.codex.use_credits: true` to allow paid credits. The optional `quota_limits.short` and `quota_limits.long` settings on each worker are percentages used from 1 to 100, both defaulting to 100. Short windows last less than a day. A lower limit pauses new turns even when credits are allowed. When several windows reach their limits, orch waits for the latest reset plus `limits.quota_margin_s`. Before submitting a task, Autopilot checks the selected worker’s quota, reusing any active pause. If the wait would exceed `limits.quota_max_wait_h`, Autopilot stops without submitting the task. Resume after the indicated time.

## Autopilot

Autopilot works through a planned milestone one task at a time. It uses headless Claude Code to draft missing specs and, by default, review changes. It then merges and verifies reviewed tasks on the milestone's integration branch.

If a task needs attention, Autopilot parks it and continues with independent tasks. Its dependents wait until it merges. Run `orch autopilot status` to see the parked tasks, reasons and suggested commands. After addressing them, use `orch autopilot resume cpp-app --goal demo` when the run has stopped. Manual resume rechecks each task. An automatic restart keeps the parked list.

New runs stop after three parked tasks by default, excluding abandoned tasks. Set `autopilot.max_failures` to `null` to disable this limit. `autopilot.max_tasks` defaults to `null` for the entire milestone. Tasks that pass checks over their own token budget still get reviewed. Manual resume uses the current budgets from the configuration file and preserves usage and counters. Automatic restart keeps the saved budgets. The TUI reloads the file before start, resume and acceptance. Reopen the TUI if you change `server.data_dir`.

Set `roles.reviewer.profile` to a Codex or Claude Code profile to send the review pack to that worker in read-only mode. Each attempt has a 20-minute timeout by default (`roles.reviewer.timeout_min`). If you set `autopilot.planner_cost_budget_usd`, choose Claude Code because Codex does not report cost. If the reviewer changes files or HEAD, orch discards its answer and fails the task. Inspect the worktree before running `orch reopen <id>`.

If the planner or reviewer is temporarily unavailable, Autopilot retries twice by default, after 60 and 300 seconds. For quota errors it waits until the reset plus a minute, or 30 minutes if the reset is unknown. If the reset plus the margin has already passed, Autopilot retries immediately once. Another expired reset triggers the default wait. Quota waits total at most 24 hours per run by default. Failed calls count toward the budget. Check `orch autopilot status` for the reason and retry time. Direct `orch planner spec` and `orch planner review` commands report the error immediately.

Keep `orch server` running with scheduling enabled to recover from a process exit. By default the server tries once between task merges. A failed preflight counts as an attempt. Stopping the server during a lock wait or preflight leaves the attempt available. A merge or manual resume resets the count. Set `autopilot.auto_restart` to `0` to disable recovery. The server leaves stopping and stopped runs alone.

1. Start with a small milestone. With Claude Code available and `demo` defined as a one-task milestone in `plans/cpp-app.yaml` (relative to the project's planning directory), add low budgets to `my-orch.yaml` and start the run.

   ```yaml
   autopilot:
     max_tasks: 1
     worker_token_budget: 200000
     planner_token_budget: 50000
   ```

   ```powershell
   uv run orch --config my-orch.yaml autopilot start cpp-app --goal demo
   ```

2. Run `uv run orch --config my-orch.yaml tui` and press `u` to watch progress and budget usage in the **Autopilot** tab.
3. When the run completes, inspect the acceptance view. If you're satisfied with the changes, accept the milestone to merge it into the base branch and type the milestone ID to confirm.

   ```powershell
   uv run orch --config my-orch.yaml autopilot show cpp-app --goal demo
   uv run orch --config my-orch.yaml autopilot accept cpp-app --goal demo
   ```

By default, orch deletes a standalone task's local branch after merging it into the task's recorded base, even if that differs from the project default. When the base is a registered integration branch, orch keeps the task branch until milestone acceptance. This applies to both manual and Autopilot merges. Acceptance reports deleted branches and warnings, and keeps the integration branch if an unfinished task still needs it. Set `delete_branch_after_merge: false` in the project to keep all branches. You can still use `orch autopilot show` after cleanup.

Automatic merges go only into the registered integration branch (`dev/demo` by default). Only a human can start, resume, or accept a run. [DESIGN.md §13](DESIGN.md)

## Safety model

- Workers run in Codex's `workspace-write` sandbox inside a dedicated worktree; `danger-full-access` is never the default.
- Build and test commands come from the configuration. Review them before saving a project.
- Approve, merge, and milestone acceptance are human-only **L2** operations available only in the CLI and TUI. The HTTP API exposes none of them. The Claude Code and Antigravity guards also block agents from running Autopilot start, resume, and accept commands. The hooks guard against accidental invocations by planner sessions.
- See [SECURITY.md](SECURITY.md).

## Configuration and data

- `orch.yaml`: workers, model **profiles** (tasks name a profile, not a model), **routing** by tag with an escalation ladder, limits (parallelism, timeouts, token budget, recovery) and projects. Keep real project configs in a private planning repository and point to them with `--config` or `ORCH_CONFIG`.
- Data: `~/.orch/tasks/<id>/{meta.json, events.jsonl, rounds/}` — files are the database.

### Task limits

A timeout fails a test by default in both `tests` and `checks`. For a program that never exits on its own, set `timeout_is_pass: true` on that entry.

By default, each worker turn can run for 120 minutes. Set `limits.task_timeout_min` and `limits.token_budget_per_task` to positive integers to limit a task cycle, or leave either at `null` for no limit. Quota waits and time waiting for the project's test lock are excluded from the task timeout. Fix rounds and milestone budgets still apply.

The audit flags changes above `projects.<name>.max_changed_files` (default 50). Use `files_hint` to point the worker to likely files. The review pack highlights changes outside those paths and files with changed line endings. Only headless reviews are subject to `limits.max_review_rounds`. People can always request another change with `orch review`.

orch checks `--config`, `ORCH_CONFIG`, the current directory’s `orch.yaml`, the source repository’s `orch.yaml` (source installs only), then the home configuration. In a repository registered at home, orch warns and skips a file found only through the current directory. Explicit paths always win. Other configurations still default to `~/.orch` for data.

Omit `model` or `effort` to use the worker's own default. Codex receives `--json` automatically. A profile's `effort` can be any name matching `[a-z][a-z0-9_-]*` that its worker supports.

## How this project is built

orch is developed the way it works: Claude Code writes a specification for each change (see [`specs/`](specs/), with shared rules in [`specs/_conventions.md`](specs/_conventions.md)), Codex implements it, and Claude reviews the diff and runs the full test suite before each commit. The design document is [DESIGN.md](DESIGN.md) (Chinese).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[Apache License 2.0](LICENSE)
