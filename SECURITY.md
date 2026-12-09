# Security

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **"Report a vulnerability"** (Security → Advisories) on this repository rather than in a public issue. You should get an answer within a week.

## Threat model in brief

orch coordinates agents that run on your machine under your user account. It is designed to limit **mistakes** by agents, not to contain a malicious process that already runs as you.

What orch enforces:

- **Isolation.** Each task runs in its own git worktree and branch. The worker (Codex) runs in Codex's `workspace-write` sandbox; `danger-full-access` is never a default.
- **Commands come from configuration.** Build and test commands are taken only from `orch.yaml`; agent output never becomes a command orch executes.
- **Audits.** Each round checks HEAD movement, forbidden paths and the number of changed files; kill-by-name commands are recorded as warnings.
- **Human-only approve and merge (L2).** These exist only in the CLI and the TUI and are never exposed over HTTP. The local HTTP API (`orch server`) listens on `127.0.0.1` only, checks the `Host` header, and requires a bearer token from `server.json` plus `Content-Type: application/json` and a same-origin `Origin` for its L1 write routes (submit, reopen, abort, schedule).
- **Claude Code guard.** `orch setup-claude` installs deny rules and a PreToolUse hook that block the planner session from running the approve and merge subcommands.

Known limits:

- The Claude Code hook matches command text. It stops accidental or naive invocations; a process running as your user could still edit files, call Python directly or read `server.json`.
- Configuration edits (including build and test commands) are equivalent to code execution. The TUI writes them only in-process; keep your `orch.yaml` and planning repository under your own control.
- Transparent-encryption or endpoint-security products can interfere with sandboxed file access; `orch doctor` probes this.
