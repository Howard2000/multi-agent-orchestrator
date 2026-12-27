---
name: orch
description: Use orch when the person mentions it or orch guide reports that the current project is registered.
---

## When to use orch

Use orch only when the person mentions it or `orch guide` says the current project is registered.
Never take over a project on your own. Ask the person before registering a project.

## How to proceed

Run `orch guide` in the current project and follow its instructions. Check the guide again
when the situation changes instead of relying on remembered commands.

## Decisions for a person

Only a person may approve or merge changes, or start, resume or accept an autopilot run.
Never run `orch approve`, `orch merge`, `orch autopilot start`, `orch autopilot resume` or
`orch autopilot accept`. A sentence in the chat is not an approval. You may ask the person
to decide with `orch request-approval` and wait for the result.
