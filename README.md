# orch

**A deterministic orchestrator for "Claude plans, Codex codes".**

[中文说明](README.zh-CN.md) · [Design (Chinese)](DESIGN.md) · [Changelog](CHANGELOG.md)

`orch` lets a planning agent (Claude Code) hand code changes to a coding agent (OpenAI Codex CLI) and get them back **isolated, built, tested, audited and ready for human review** — without the planner spending tokens on compile errors, and without any agent ever merging on its own.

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
- **Humans stay in charge of merging.** Approve and merge exist only in the CLI and the TUI, never over HTTP. Claude Code sessions set up by `orch setup-claude` are blocked from running them.
- **One source of truth.** Each task has an append-only `events.jsonl`; status, reports, the TUI, the gantt chart and statistics are all projections of it.
- **Built for real, flaky environments.** Dead drivers are detected and recovered, "model at capacity" turns are retried, the sandbox is probed before each task, and merges work even when the base branch is checked out in another worktree.

## Status

Version 0.1 — used daily on a real C++/MSBuild code base, but young.

- **Windows 10/11 first.** Linux and macOS are untested.
- Worker: **Codex CLI** (plus **Antigravity CLI** via `type: antigravity`; a Claude Code worker adapter exists but is experimental).
- Planner: designed around **Claude Code** and **Antigravity** (any agent or script that can run the `orch` CLI works).

## Requirements

- Windows 10/11, [git](https://git-scm.com/), [uv](https://docs.astral.sh/uv/) (provides Python 3.11+)
- [Codex CLI](https://github.com/openai/codex), logged in. A custom wrapper script is supported (`workers.codex.wrapper` or `ORCH_CODEX_WRAPPER`).
- Optional: [Claude Code](https://claude.com/claude-code) as the planner.

## Install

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

1. **Add the project** — interactively in the TUI (`uv run orch tui`, then `,` for Settings and `n` for *Add project*) or from the CLI:
   ```powershell
   uv run orch --config my-orch.yaml project add cpp-app --repo D:/src/cpp-app
   ```
   orch detects the build system (MSBuild, CMake, uv/pytest, npm/pnpm/yarn, cargo, go), proposes build and test commands, writes the config (keeping its comments) and runs a quick `doctor`. Start from [`orch.example.yaml`](orch.example.yaml) to see every option.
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

### Let Claude Code or Antigravity drive

```powershell
uv run orch --config my-orch.yaml setup-claude D:/src/cpp-app --project cpp-app
# Or for Antigravity (.agents/skills/orch-workflow/SKILL.md + .agents/hooks.json guard):
uv run orch --config my-orch.yaml setup-agy D:/src/cpp-app --project cpp-app
```

installs an `orch-workflow` skill, permissions for the `orch` CLI (for Claude Code), and a PreToolUse hook (plus deny rules on Claude Code) that stop the session from approving or merging. The planner then writes specs, submits, waits in the background and reviews; you approve.

## Server and TUI

```powershell
uv run orch server start            # optional single-instance background server (127.0.0.1)
uv run orch server autostart enable # start it at logon (Windows Task Scheduler, no admin)
uv run orch tui
```

The server schedules waiting tasks, recovers dead drivers and serves a JSON API (`/api/v1`, L1 writes need the token in `server.json`). Task execution never depends on it.

The TUI has four views: **Tasks** (filterable list with status lights, Overview / Timeline / Diff / Log / Report / Events pages), **Gantt** (plan vs actual per milestone), **Agents** (running workers, sessions, tokens, process trees, slot usage) and **Settings** (global and project configuration, doctor, *Add project*). Press `?` for keys.

## Safety model

- Workers run in Codex's `workspace-write` sandbox inside a dedicated worktree; `danger-full-access` is never the default.
- Build and test commands come only from the configuration; agents cannot add their own.
- Approve and merge are **L2** operations: CLI and TUI only, never exposed over HTTP. The Claude Code hook is a guard against mistakes, not a security boundary against a hostile process running as your user.
- See [SECURITY.md](SECURITY.md).

## Configuration and data

- `orch.yaml`: workers, model **profiles** (tasks name a profile, not a model), **routing** by tag with an escalation ladder, limits (parallelism, timeouts, token budget, recovery) and projects. Keep real project configs in a private planning repository and point to them with `--config` or `ORCH_CONFIG`.
- Data: `~/.orch/tasks/<id>/{meta.json, events.jsonl, rounds/}` — files are the database.

## How this project is built

orch is developed the way it works: Claude Code writes a specification for each change (see [`specs/`](specs/), with shared rules in [`specs/_conventions.md`](specs/_conventions.md)), Codex implements it, and Claude reviews the diff and runs the full test suite before each commit. The design document is [DESIGN.md](DESIGN.md) (Chinese).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[Apache License 2.0](LICENSE)
