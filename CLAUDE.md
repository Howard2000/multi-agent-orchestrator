# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目现状
M1–M3、R-01…R-06、M5-01…M5-05、O-001…O-012、O-015…O-020、O-021…O-051、O-054…O-057 已完成（0.2.1 已发布，之后的改动尚未发布）；O-013 已搁置；下一步是 O-058，然后是 O-052、O-053（MS-cross）；进度与下一批见 DESIGN.md §10 开头。新功能先对照 DESIGN.md 开头的“定位与取舍”。设计以 [DESIGN.md](DESIGN.md) 为准，偏离设计需同步更新该文档。

## 命令
系统无全局 python，一律经 `uv`（Python 3.14，`src/` 布局，包名 `orch`）：
- `uv sync` — 安装依赖
- `uv run python scripts/lint.py src tests` / `uv run mypy src/orch` — 代码检查与静态类型检查（本地遇透明加密自动回退 stdin 传字节给 ruff）
- `uv run pytest -m "not slow" -q` — 快速纯单测子集（约十余秒）
- `uv run pytest` / `uv run pytest tests/test_x.py::test_y` — 全部（6 个进程并行，约 5～6 分钟）/ 单个测试；加 `-n 0` 用单进程，便于调试
- 参数化测试的 id 在每个进程里必须相同：不能含进程号、当前时间或临时路径，否则并行时无法启动
- 更新依赖（`uv sync`，或依赖变化后的第一次 `uv run`）前先关掉 TUI 和 server：运行中的 `orch.exe` 无法替换
- `uv run orch ...` — 运行 CLI
- 端到端验收（真实 Codex，约 1~2 分钟）：`uv run python examples/toy/setup_toy.py`（重建 `~/orch-toy`，会清掉能力文件）→ `uv run orch --config examples/toy/orch.yaml doctor toy`（零 token）→ `uv run orch --config examples/toy/orch.yaml run examples/toy/tasks/T-0001.md`。有能力文件时 `auto` 选 `agent+verify`：Codex 一轮内自行编译修好 stamp（实测 ~4.4k 计费 token）；不跑 doctor 则走 `orchestrator` 模式：首轮编译失败 → 自动回灌 → 第二轮修好（~5 万 token）。两者都应停在 `awaiting_review`。不含 Codex 的快速自检：`uv run python examples/toy/probe_toy.py`
- pytest 临时目录固定在仓库内（`pyproject.toml` 的 addopts）：Codex 沙箱以另一 Windows 身份运行，它在 `%TEMP%` 下建的目录普通用户无权访问。Codex 侧必须用 `--basetemp=.pytest-tmp-codex`。

## 用 orch 处理目标项目任务（Claude 的工作流）
1. 读目标项目代码 → 写 `tasks/<id>.md`（frontmatter：id/project/title/tags/files_hint/acceptance）。
2. `uv run orch --config <cfg> submit tasks/<id>.md`，再用 `run_in_background` 执行 `uv run orch --config <cfg> wait <id>`，等通知，不要轮询。
3. `orch report <id>` / `orch diff <id>` 审查。返工一轮的 token 平均只有首轮的一成多，但每次都要重跑检查和审查，所以意见一次写全：`orch review <id> --request-changes <意见.md>`，然后再 wait；通过用 `orch review <id> --pass`（→ `awaiting_human`）。
4. 批准与合入只能由用户执行（`orch approve <id> [--merge]`；R-06 起另有单独的合并子命令）。需要用户决定时可以运行 `orch request-approval ...`，它打开一个窗口由用户本人回答；`--yes` 默认无效（O-041）。Claude 被 `.claude/settings.json` 的 deny 规则和其中的 PreToolUse 钩子（`python -m orch.claude_hook`）拦截；钩子按命令文本匹配，命令或 commit 信息里不要出现 "orch" 紧跟 "approve" 或 "merge" 的字样。
   `orch guide` 说明当前仓库的下一步；登记在主配置 `~/.orch/orch.yaml` 的项目，命令要先经人批准才会执行（O-040）。
5. 新机器 / 新项目先跑 `orch doctor <project>`，`validation: auto` 据此选 `agent+verify` 或 `orchestrator`。

## 开发方式
本项目自身也按"Claude 规划/审查、Codex 编码"开发：Claude 在 `specs/` 写任务说明（共同约定见 `specs/_conventions.md`），经 `scripts/dispatch.ps1`（Codex wrapper 由 `-Wrapper` 或 `ORCH_CODEX_WRAPPER`（先进程、后用户级环境变量）指定，都没有才用 `codex`——回退到别的 Codex 安装会因沙箱 capability SID 不同而写入被拒，见 DESIGN §0；stdin 传提示词，`--cd` 指向本仓库，`workspace-write`）交给 Codex 实现；Claude 在沙箱外跑 `uv run pytest` 并审 diff，失败/意见用 `exec resume <id> -` 回灌，通过后一任务一提交。运行记录放 `.codex-runs/`（已 gitignore）。

## 是什么
通用多 Agent 编排器（Python 3.11+，Windows 原生）：
- Claude Code = Planner/Reviewer，只通过 `orch` CLI 交互（submit/status/wait/report/diff/review/reopen/abort），**永不调用批准与合并子命令**（仅人用）。
- Codex = Worker，经配置的 wrapper（`workers.codex.wrapper`）调用，在独立 git worktree + `workspace-write` 沙箱内改代码，不编译、不提交。
- Orchestrator = 确定性程序：队列、状态机、worktree、编译/测试闭环、审计、事件日志；不做"判断"。
- `orch server`（可选常驻，单实例）：标准库 HTTP 服务（只读 API + `/api/v1` L1 写接口 + SSE）、定时调度与驱动死亡恢复，只监听 127.0.0.1；`orch tui`（textual）是主要界面（Tasks/Gantt/Agents/Settings）；无依赖的只读网页看板保留作兜底。
- 本仓库将开源：**任何具体目标项目、公司或本机环境的信息都不进本仓库**（代码、测试、示例、文档、specs、commit 信息）。真实项目的 `orch.yaml`、standing rules、冒烟 wrapper、任务说明/计划/交接记录放在该项目的私有规划仓库（经 `ORCH_CONFIG` / `--config` 和 `planning_dir` 引用）；本机特有说明见 `CLAUDE.local.md`（不提交）。示例一律用 `cpp-app` / `demo` / toy。发布前用 `scripts/check_public.py --denylist <私有 denylist>` 扫描。

计划目录与模块职责见 DESIGN.md §9（cli/daemon/codex/runner/worktree/events/web）。

当前重心：Claude Code 规划/审查 + Codex 改代码与跑测试。`src/orch/workers/claude_code.py`（Claude Code 作为 Worker）只是实验性占位，仅用假程序测过，暂不投入。

## 必须遵守的实测约束（DESIGN.md §0）
- **提示词一律经 stdin 传给 Codex**（`exec ... -`，UTF-8 无 BOM）：wrapper 是 `.cmd`，命令行里的 `& | < > "` 会被 cmd 二次解析破坏。
- Codex 参数统一用 `-c key=value` 覆盖（`model_reasoning_effort`、`sandbox_mode`）；`exec resume <id>` 不支持 `-s`。
- 用 `--json` 事件流做实时监控/token 统计，`-o <file>` 取最终报告；session id 从输出提取。`--json` 格式随版本变化，解析需容错。
- **编译/测试由编排器在沙箱外执行**：Codex 沙箱内 MSBuild 的 FileTracker 报 `E_ACCESSDENIED`。build/test 命令只来自配置白名单，不由 Agent 生成。
- 部分环境有透明加密：msys/Git Bash 读源码得到密文（本仓库里 Codex 新写的文件也是如此，读写一律用 Read 工具/Python/PowerShell/git.exe）。编排器的文件读写用 Python/PowerShell/git.exe，不要依赖 msys 工具处理目标仓库源码。
- 默认不使用 `danger-full-access`（Claude Code auto mode 也会拦截创建此类 agent 的脚本）。
- 从不自动合入；`merged` 只能由人触发。唯一例外（计划中的 autopilot，DESIGN §13）：编排器可把审查通过的任务合入 autopilot 自己创建并登记的集成分支；合入主分支仍只由人执行。
- 路线图：`ROADMAP.md` 与 `planning/plans/orch.yaml`（`uv run orch --config planning/orch.yaml progress orch`）；完成或调整计划时同步更新这两个文件。

## 核心架构要点
- 状态机（§2）：draft→queued→preparing→coding→checking→auto_review→awaiting_review→review_passed→awaiting_human→（approved：已批准未合入）→merged；`checking` 按顺序执行 `checks`（或由 `build`/`tests` 转换的列表），失败进入 `fixing`，编排器把去重后的前 N 条错误（file:line + msg）自动 `codex exec resume` 回灌，不消耗 Claude token，上限 `max_fix_rounds`；超时/超预算/审计违规→failed（保留 worktree）。
- 隔离（§3）：每任务 worktree `<worktree_root>/<task-id>`，分支 `orch/<task-id>`；每轮前后审计 HEAD 与 dirty 文件哈希，检查 `forbidden_paths` 和 `max_changed_files`。
- 事件（§6）：每任务 `events.jsonl` 追加写，是看板与评测统计的**唯一数据源**；新增功能应通过新增事件类型而非旁路状态。
- 存储：文件即数据库 `~/.orch/tasks/<id>/{meta.json,events.jsonl,rounds/r<N>.*}`。
- 配置 `orch.yaml`（§4）：任务引用 profile 名而非模型名；routing 按 tag 选 profile，失败按 ladder 升级。
- 任务说明 `tasks/<id>.md`：YAML frontmatter（id/project/title/tags/profile/files_hint/acceptance）+ 正文（§5）。
- Windows 进程管理：abort 必须用 Job Object 或 psutil 杀掉整个进程树（codex/node/MSBuild）。

## 落地顺序
M1 单任务闭环 → M2 调度+看板 → M3 Claude 接入 → M3.5 脱敏 → R 可靠性 → M5 server/TUI → M4 统计评测。当前进度与下一批见 DESIGN.md §10 开头；待确认风险见 §11。
