# Contributing

Thanks for your interest in orch. Issues and pull requests are welcome.

## Development setup

```powershell
uv sync                    # Python 3.14 via uv; installs the TUI extras and pytest
uv run pytest              # full suite (roughly 5 minutes with 6 processes)
uv run pytest -n 0         # single process, for example with a debugger
uv run pytest tests/test_x.py::test_y
```

- Temporary test directories live inside the repository (`.pytest-tmp-*`, see `pyproject.toml`), because the Codex sandbox runs as a different Windows account that cannot read directories under `%TEMP%` created by your user.
- The end-to-end check with real Codex is described in the README quick start (toy project).

## How changes are made here

Most changes follow the same loop orch automates:

1. A specification in `specs/` describes the change: background, exact behaviour, files to touch, and the tests to add. Read `specs/_conventions.md` first — it lists the rules every change follows (allowed dependencies, encoding, Windows specifics, test conventions).
2. The implementation comes with tests; the full suite must pass.
3. `DESIGN.md` is the source of truth for the design. If a change deviates from it, update it in the same pull request.

You do not have to use Codex or Claude to contribute — a normal pull request with tests is fine.

## Rules

- **No project-, company- or machine-specific information** in code, tests, examples, docs or specs. Use the generic examples (`cpp-app`, `demo`, the toy project). Before opening a pull request you can scan with your own list of private terms:
  ```powershell
  uv run python scripts/check_public.py --denylist <your-private-terms.txt>
  ```
- Runtime dependencies are limited to the standard library, `pyyaml` and `psutil`; `textual` and `ruamel.yaml` only inside `orch/tui/` (and `ruamel.yaml` lazily in `orch/config_doc.py`).
- Read and write text as UTF-8 explicitly; keep a file's existing line endings and BOM.
- Approve and merge must stay human-only: never add an HTTP route or an automatic path for them.

## Reporting bugs

Please include the `orch --version`, Windows version, Codex CLI version, the command you ran and, if possible, the relevant part of `~/.orch/tasks/<id>/events.jsonl` (remove anything private).
