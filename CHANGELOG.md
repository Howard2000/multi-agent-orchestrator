# Changelog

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
