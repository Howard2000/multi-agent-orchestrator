# R-04: doctor probes per-file write access inside the sandbox

Read first: `specs/_conventions.md`, `DESIGN.md` §0 (row "沙箱写权限按 Codex home 区分"), §3, then `src/orch/doctor.py` (whole file), `src/orch/worktree.py` (`ORCH_TMP`, `create_worktree`, `git`), `src/orch/workers/codex.py` (`sandbox_exec` only), `src/orch/config.py` (`Project`), and `tests/test_doctor.py`. Read nothing else unless you need a signature.

## Background (real incident, generic form)
On Windows the Codex sandbox runs commands with a restricted token. Writing a file requires, besides the normal ACL, that the file's ACL grants one of the token's capability SIDs. Each Codex home (`CODEX_HOME`) has its own SIDs. Codex adds an inheritable ACE for its SID on the writable root only; existing children do not receive it, only files created or rewritten afterwards. Result: in one repository 34 of 66 tracked files (and new files in some existing directories) were not writable for one Codex installation while all were writable for another. The existing `sandbox` preflight (`whoami`) cannot detect this; the worker just fails to write, mid-turn.

## 1. New doctor check `sandbox_write` (`doctor.py`)
- Runs right after the `sandbox` check, only when that check passed; skipped with the same reasons as `sandbox` (unsupported worker, `danger-full-access`, preflight disabled) or `"sandbox unavailable"`.
- Target directory = where the worker will run: the doctor's checkout when `project.isolation == "worktree"` (so the check must run after the `worktree` check and is skipped with `"worktree unavailable"` if that failed), otherwise `project.repo`. This means reordering: `sandbox` stays first; `sandbox_write` comes after `worktree`.
- Outside the sandbox, the orchestrator:
  - lists tracked files with `git ls-files -z` in the target directory;
  - writes, under `<target>/<ORCH_TMP>/sandbox-write/`, a file list (UTF-8, one relative path per line) and a probe script (module constant in `doctor.py`, stdlib only);
  - runs `worker.sandbox_exec([sys.executable, "-I", "<probe script>", "<list>", "<result json>"], cwd=target, sandbox=project.sandbox, env=<the same worktree-local TEMP/TMP env the other sandbox checks use>, timeout_s=300, log_path=..., abort=abort)`.
- The probe, for every listed file: `open(path, "r+b")` and close without writing (content and mtime must not change). For every distinct parent directory of listed files plus the target root: create and delete a uniquely named empty file `.orch-write-probe-<random>`. It records failures as `{path, kind: "file"|"dir", error: "<ExcType>: <winerror or errno>"}` and writes `{checked_files, checked_dirs, failures}` JSON. It never stops early; it caps the recorded failures at 200 but still counts all of them (`failed_total`).
- Result:
  - probe could not run (non-zero exit without a result file, timeout): `fail` with the log tail; if the interpreter itself could not be started in the sandbox, say so explicitly in the detail.
  - no failures: `ok`, detail `"<n> files and <m> directories writable in the sandbox"`.
  - failures: `fail`, detail = count, the first 20 paths, and this hint (module constant, generic): "The worker's sandbox identity lacks write access on these paths. On Windows each Codex home has its own sandbox capability SIDs; ACEs that Codex adds to the writable root are not propagated to files that already existed. Make sure the worker runs through the configured wrapper (one fixed CODEX_HOME). To repair a checkout, re-apply inheritance to its children as the owning user, e.g. `icacls \"<target>\\*\" /reset /T /C /Q`, then re-run `orch doctor`."
  - Record `report.capabilities["sandbox_write"] = (status == "ok")` when the check ran.
- Remove the `<ORCH_TMP>/sandbox-write/` directory afterwards (best effort; ignore failures because the sandbox may own files there).
- The probe must not touch `.git/`, and only files from `git ls-files` (never untracked or ignored files).

## 2. Tests (`tests/test_doctor.py`)
Use the existing fake worker pattern; its `sandbox_exec` may run the command directly (no real sandbox).
- All writable → `ok`, capability true, file contents and mtimes unchanged, probe directory removed.
- One tracked file made read-only (`os.chmod(path, stat.S_IREAD)`; restore in teardown) → `fail`, detail lists that path and contains the hint; other files still checked (`checked_files` equals the number of tracked files).
- Non-writable directory simulation is optional (skip on platforms where it is not reliable).
- Probe ignores untracked files and `.git`.
- Skips: `sandbox` failed → `sandbox_write` skipped with "sandbox unavailable"; `danger-full-access` → skipped; `isolation: in_place` targets the repo; worktree mode targets the doctor checkout.
- Probe exits without result file → `fail` with log tail.

## Files
modify `src/orch/doctor.py`, `tests/test_doctor.py`.
