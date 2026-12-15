# orch plan

<!-- orch:gantt:begin -->
```mermaid
gantt
    title orch
    dateFormat YYYY-MM-DD
    axisFormat %m-%d
    section Resume automatically after the worker's quota window
    Resume automatically after the worker's quota window due :milestone, m_MS_quota, 2026-12-12, 0d
    O-001 Quota-window pause and automatic resume (built-in and config :done, p_O_001, 2026-12-11, 2d
    O-001 actual :done, a_O_001, 2026-12-10, 1d
    section Tray and notifications (M5-05)
    Tray and notifications (M5-05) due :milestone, m_MS_notify, 2026-12-14, 0d
    O-002 Tray icon, Windows notifications, open the TUI from the tray :done, p_O_002, 2026-12-11, 3d
    O-002 actual :done, a_O_002, 2026-12-10, 1d
    section Antigravity planner and worker integration
    Antigravity planner and worker integration due :milestone, m_MS_agy, 2026-12-12, 0d
    O-015 Antigravity follow-ups hook false positives on file contents :done, p_O_015, 2026-12-11, 1d
    O-015 actual :done, a_O_015, 2026-12-11, 1d
    section Autopilot unattended work towards a milestone
    Autopilot unattended work towards a milestone due :milestone, m_MS_autopilot, 2026-12-24, 0d
    O-003 Planner adapter headless Claude Code writes specs and review :done, p_O_003, 2026-12-14, 4d
    O-003 actual :done, a_O_003, 2026-12-10, 1d
    O-004 Integration-branch policy automatic merge only into a regist :done, p_O_004, 2026-12-14, 3d
    O-004 actual :done, a_O_004, 2026-12-10, 1d
    O-005 Autopilot loop milestone goal, task selection, budgets and s :done, p_O_005, 2026-12-18, 4d
    O-005 actual :done, a_O_005, 2026-12-10, 1d
    O-006 TUI autopilot panel and milestone acceptance view (human mer :done, p_O_006, 2026-12-22, 3d
    O-006 actual :done, a_O_006, 2026-12-11, 1d
    section Release 0.2.0
    Release 0.2.0 due :milestone, m_MS_0_2, 2026-12-28, 0d
    O-007 Release 0.2.0 docs, changelog, release notes :done, p_O_007, 2026-12-26, 1d
    O-007 actual :done, a_O_007, 2026-12-11, 1d
    section Release 0.2.1 fixes after 0.2.0
    Release 0.2.1 fixes after 0.2.0 due :milestone, m_MS_0_2_1, 2026-12-15, 0d
    O-016 Intermittent PermissionError reading meta.json under concurr :done, p_O_016, 2026-12-12, 1d
    O-016 actual :done, a_O_016, 2026-12-11, 4d
    O-017 TUI Autopilot tab survives a malformed plan file in one proj :done, p_O_017, 2026-12-12, 1d
    O-017 actual :done, a_O_017, 2026-12-11, 4d
    section Statistics and evaluation (M4)
    Statistics and evaluation (M4) due :milestone, m_MS_stats, 2027-01-06, 0d
    O-008 orch stats rejection rate, tokens and wall time per merged t :done, p_O_008, 2026-12-29, 3d
    O-008 actual :done, a_O_008, 2026-12-14, 1d
    O-009 Classify review rejections and feed recurring ones into stan :done, p_O_009, 2027-01-01, 3d
    O-009 actual :done, a_O_009, 2026-12-14, 1d
    section TUI polish status animations and tray
    TUI polish status animations and tray due :milestone, m_MS_ux, 2026-12-15, 0d
    O-010 Status animations bottom-up phase dots, blinking attention,  :done, p_O_010, 2026-12-29, 2d
    O-010 actual :done, a_O_010, 2026-12-14, 2d
    O-019 Tray Open TUI focuses the running TUI instead of opening ano :done, p_O_019, 2027-01-05, 2d
    O-019 actual :done, a_O_019, 2026-12-14, 2d
    section TUI polish, part 2 (autopilot run)
    TUI polish, part 2 (autopilot run) due :milestone, m_MS_polish, 2027-01-11, 0d
    O-011 Agents view sparklines (tokens and duration per worker turn, :p_O_011, 2027-01-04, 2d
    O-012 Compact Settings form (label and value on one line, fewer bl :p_O_012, 2027-01-04, 1d
    O-018 Clickable key hints in the TUI action and key bars (a click  :p_O_018, 2027-01-04, 1d
    O-020 Stats follow-ups skip unreadable task metadata in orch stats :p_O_020, 2027-01-04, 1d
    section Project map as a Settings tour (design to be discussed)
    Project map as a Settings tour (design to be discussed) due :milestone, m_MS_map, 2027-01-20, 0d
    O-013 Project map (planner, orch, drivers, workers, worktrees, bui :p_O_013, 2027-01-06, 4d
    section MCP server (L1 only)
    MCP server (L1 only) due :milestone, m_MS_mcp, 2027-01-14, 0d
    O-014 MCP server exposing L1 operations wait stays on the CLI :p_O_014, 2027-01-12, 2d
```
<!-- orch:gantt:end -->
