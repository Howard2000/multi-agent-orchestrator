# orch

**让不同厂商的 AI 编码 Agent 协作：Agent 提交成果，orch 核实证据，人做决定。**

[English](README.md) · [设计文档](DESIGN.md) · [更新记录](CHANGELOG.md)

`orch` 让规划 agent（Claude Code）把代码改动交给编码 agent（OpenAI Codex CLI），拿回来的结果已经**隔离、编译、测试、审计过，可以直接交给人审查**。规划者不用为编译错误花 token，只有人可以把改动合入基准分支。

```
 你 ──► Claude Code（规划 / 审查）──orch CLI──► orch（确定性程序）
                                                 │  队列 · 状态机 · worktree · 审计 · 事件日志
                                                 ▼
                                   每个任务一个驱动进程 ──► Codex Worker
                                                 │          在独立的 git worktree + workspace-write 沙箱里改代码
                                                 ▼
                           按配置编译 / 测试 ──► 错误自动回灌给同一个 Codex 会话
                                                 ▼
                           awaiting_review ──► Claude 审查（通过 / 打回）
                                                 ▼
                           awaiting_human ──► 由你批准、合入（只能在 CLI 或 TUI 里操作）
```

## 为什么用它

- **默认隔离**：每个任务有自己的 git worktree 和分支（`orch/<id>`）；Worker 在 Codex 的 `workspace-write` 沙箱里运行，从不提交。
- **编译-修复循环不花规划者的 token**：编译和测试命令只来自你的配置，在沙箱外执行；去重后的前 N 条错误自动回灌给同一个 Codex 会话。
- **每次改动都审计**：每一轮检查 HEAD 是否被移动、是否改了禁止的路径、改动文件数是否超限、有没有按进程名杀进程。
- **合入基准分支由人掌控**：批准、合并和里程碑验收只在 CLI 和 TUI 中提供，均不通过 HTTP 暴露。Claude Code 和 Antigravity 的防护也会拦截 agent 启动、恢复和验收 Autopilot 的命令。
- **唯一数据源**：每个任务有一个只追加的 `events.jsonl`，状态、报告、TUI、甘特图和统计都由它推导。
- **为真实、不稳定的环境而做**：驱动进程死掉会被发现并自动恢复；模型满载时会重试；每个任务开工前先检查沙箱；base 分支检出在另一个 worktree 时也能正确合并。

## 现状

0.2 版。已在一个真实的 C++/MSBuild 项目上日常使用，但还很年轻。

- **以 Windows 10/11 为主**，Linux 和 macOS 未测试。
- Worker：**Codex CLI**（另支持 **Antigravity CLI** `type: antigravity`，以及实验性的 Claude Code Worker 适配器）。
- 规划者：围绕 **Claude Code** 与 **Antigravity** 设计（任何能执行 `orch` 命令的 agent 或脚本都可以）。

## 前置条件

- Windows 10/11、[Git](https://git-scm.com/)（使用 `prepare` 的项目需要 Git 2.41 起提供的全局选项 `--attr-source`）、[uv](https://docs.astral.sh/uv/)（用来提供 Python 3.11+）
- [Codex CLI](https://github.com/openai/codex)，并已登录。支持自定义 wrapper 脚本（`workers.codex.wrapper` 或环境变量 `ORCH_CODEX_WRAPPER`）。
- 可选：[Claude Code](https://claude.com/claude-code)，作为规划者。

如果 `PATH` 中已有 Codex，填写 `wrapper: codex` 即可。在 Windows 上，orch 按顺序查找 `PATH` 中的绝对路径，在每个目录中依次尝试 `PATHEXT` 中的扩展名。只有当 `PATH` 中明确列出当前目录的绝对路径时，orch 才会搜索该目录。因此 `npm test` 可以直接启动 `npm.cmd`。运行 `orch doctor demo` 可查看选中的 Worker 路径及其他匹配项。如果各个版本的沙箱权限不同，可以在 `workers.codex.wrapper` 中指定所需的完整路径。

## 在 Windows 上一次安装

以普通用户身份在 PowerShell 5.1 或更高版本中运行以下命令。[安装脚本](scripts/install.ps1)使用 GitHub 最新发布所附的 wheel 文件。没有 wheel 时会停止。PyPI 上的 `orch` 属于另一个项目。

```powershell
irm https://raw.githubusercontent.com/Howard2000/multi-agent-orchestrator/main/scripts/install.ps1 | iex
orch --version
```

脚本会在缺少 uv 时安装它，使用 uv 管理的 Python 3.14，安装 TUI 和托盘所需的依赖，并为当前和新开的终端设置 PATH。脚本会给出缺少的工具的安装地址。请自行安装并登录 Agent。

要指定本地 wheel 文件或下载地址，可给保存下来的脚本传入 `-Source`，或在执行管道命令前设置 `ORCH_INSTALL_SOURCE`。用 `-DryRun` 预览步骤，用 `-NoSetup` 跳过 Agent 设置。

```powershell
.\scripts\install.ps1 -Source .\dist\orch-0.3.0-py3-none-any.whl -DryRun
orch setup --dry-run
orch setup
```

`orch setup` 会先列出改动并征得同意，再为检测到的 Claude Code 和 Codex 分别在 `~/.claude` 和 `~/.agents` 中安装技能。它会先备份 Claude 设置，再写入拒绝规则和 PreToolUse 钩子。安装新 Agent 后可再次运行。用 `--yes` 跳过设置确认。Antigravity 请使用项目级命令 `orch setup-agy`。

### 升级与卸载

先关闭所有运行中的 orch 程序，包括服务器和 TUI。运行 `orch upgrade` 升级到最新发布版，也可用 `orch upgrade --source <wheel文件或地址>` 指定安装包。在 Windows 上升级在后台运行。请在 `~/.orch/upgrade.log` 中查看结果和修复命令（设置了 `ORCH_HOME` 时日志在该目录中）。也可重新运行安装脚本。下次正常使用 orch 时，会更新由 setup 安装且未经修改的技能。

Claude 的钩子依赖已安装的 Python 环境，卸载时请**先移除 Agent 设置**。

```powershell
orch setup --remove
uv tool uninstall orch
```

移除时会根据 orch 主目录下的 `setup.json` 保留改过的技能和无关设置。任务记录会保留。

### 从源码安装，用于开发和运行 toy 示例

```powershell
git clone <本仓库地址> orch
cd orch
uv sync              # 安装 orch、TUI 和测试工具
uv run orch --help
```

`uv sync` 会一并安装可选依赖 `orch[tui]`（`textual` 和 `ruamel.yaml`）；核心只依赖 `pyyaml` 和 `psutil`。

## 快速上手（toy 示例，约 2 分钟）

```powershell
uv run python examples/toy/setup_toy.py                      # 在 ~/orch-toy 建一个带"编译器"的小仓库
uv run orch --config examples/toy/orch.yaml doctor toy       # 探测沙箱能力，不花 token
uv run orch --config examples/toy/orch.yaml run examples/toy/tasks/T-0001.md
uv run orch --config examples/toy/orch.yaml report T-0001
uv run orch --config examples/toy/orch.yaml diff T-0001
```

任务应停在 `awaiting_review`：Codex 加了一个函数，toy "编译器"按一条它事先猜不到的规则拒绝了第一次提交，orch 把错误回灌回去，直到编译通过。不想调用 Codex 时，可以用 `uv run python examples/toy/probe_toy.py` 检查示例环境。

## 用在你自己的项目上

### 让 Agent 提议配置

在仓库、子目录或任务工作树中运行 `orch guide` 即可查看下一步。即使还没有配置也能使用。它只读取当前状态，不改文件，也不运行检查。`orch guide --json` 返回状态、指引文本和相关字段。`init` 和 `propose` 最后也会打印这份指引。

1. 在 Git 仓库中运行 `orch init`。它将目录名和检测到的基准分支登记到 `~/.orch/orch.yaml`，也可以用 `--name demo --base main` 指定。规划文件放在 `~/.orch/projects/demo/`，仓库内不会新增文件。
2. 让 Agent 在仓库外编写 YAML 文件，运行 `orch propose ../demo.yaml`。此时只校验配置，不执行提议中的命令。新提议会替换待批准的提议。
3. 在终端运行 `orch approve --setup demo`，或在 TUI 中选择 **Settings → Review proposal**，逐条核对命令。这些命令可以**在沙箱外以你的身份运行**。确认一次即可保存配置，并在基准分支的临时工作树中运行 doctor。检查失败不会撤销批准。

批准后再运行 `orch guide`。它需要与当前设置一致的完整 `orch doctor` 报告。检查或构建在沙箱中失败、在宿主机上通过，也算验证通过。Worker 或沙箱本身的故障会单独给出修复提示。若 doctor 跳过了项目的测试，首个任务会运行这些测试。对于使用 `build` 和 `tests` 的项目，仅在沙箱中测试失败不会阻止项目就绪。doctor 不会在宿主机上尝试这些测试，首个任务会在宿主机上运行它们。项目就绪后，指引会说明如何提交任务、审查改动和请求本人确认。

使用 npm 脚本的项目提议示例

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

每条命令和每个禁止修改的路径都要注明依据，推测以 `guess: 原因` 标明。在 `inputs` 中列出依赖文件，Worker 修改它们后就会等待人工确认。未列出时，orch 无法察觉这些变动。`decisions` 可省略。还可提议 `base_branch`、`sandbox`、`artifact_paths` 和 `max_changed_files`。

即使没有检查，也要先批准才能提交任务。对于主配置中的项目，orch 会将仓库路径、命令、沙箱、隔离方式和审计规则与规划目录中的 `approved.json` 比对。多个项目共用规划目录时，各自的配置审批记录会分开保存在 `.orch-setup/` 下，已有明确归属的文件保留在原处。手动修改后，即使没有提议，也可运行 `orch approve --setup demo` 重新批准。批准后的提议归档为 `proposal-approved.yaml`。确认 TUI 保存差异、`project add` 或 `project new` 也会批准所展示的项目。其他配置文件仍由用户自行管理。

如果任务因 `commands_not_approved` 停止，批准变更后可运行 `orch reopen T-1`。还未创建工作树的任务会正常启动，已中断的任务会按原模式继续。服务器每次接收提交时都会读取最新的主配置。如果批准后正在运行的 Autopilot 仍持有旧配置，恢复该次运行即可加载新配置。

`workers` 和 `planner` 的程序只能由人设置，不在本次审批范围内，也不能写入提议。这项保护用于防止误操作。以同一用户身份运行的程序仍能故意修改配置和批准记录。

### 自己添加项目

1. **接入项目**。确保 `orch` 在 PATH 上，在 Git 项目目录中运行以下命令。
   ```powershell
   orch project add cpp-app --repo .
   orch progress
   orch
   ```
   保存前请核对自动识别的构建和测试命令。找不到配置时，orch 会创建 `~/.orch/orch.yaml`，优先选用 Codex，其次是 Antigravity（`agy`），并把规划文件放在 `~/.orch/projects/cpp-app/`。设置 `ORCH_HOME` 可一起更改主配置、默认运行数据和规划文件的位置。若两种 Worker 都未安装，首次接入时会写入 Codex 配置并跳过自动快速检查。

   在仓库、子目录或任一关联的 worktree 中，若只有一个项目匹配，就可以省略项目名。运行 `orch` 查看概况，运行 `orch --help` 查看所有命令。在项目之外，`orch` 列出已登记的项目，`orch autopilot status` 列出所有运行记录。

   基础安装可将首个项目添加到新建的主配置。后续编辑需要安装 `orch[tui]`。要使用单独的配置，可运行 `orch --config my-orch.yaml project add cpp-app --repo .`，也可以在 TUI 中按 `,` 再按 `n`。全部配置项见 [`orch.example.yaml`](orch.example.yaml)。
2. **写任务说明**：一个带 YAML frontmatter 的 Markdown 文件：
   ```markdown
   ---
   id: T-0007
   project: cpp-app
   title: 调度器释放槽位提前一个周期
   tags: [bugfix]
   base_branch: topic-x        # 可选；提交时记录并锁定
   files_hint: [src/engine/Engine.cpp]
   acceptance: [build: pass]
   ---
   ## 背景 / 要改什么 / 不要动什么 / 验收标准
   ```
3. **提交、等待、审查**
   ```powershell
   uv run orch submit tasks/T-0007.md
   uv run orch wait T-0007            # 阻塞到任务停下
   uv run orch report T-0007
   uv run orch diff T-0007
   uv run orch review T-0007 --pass --notes decisions.md      # 或 --request-changes comments.md
   ```
4. **批准与合入（只能由人执行）**：`orch approve T-0007 --merge`，或在 TUI 里按 `a`。只批准不合入时任务停在 `approved`，之后用 `orch merge`（TUI 里按 `m`）或手工 `git merge` 合入，orch 会自动识别手工合并。

### 跟进审查中的遗留问题

审查通过时可用 `--open-issues notes.yaml` 留下最多 20 条问题，每条最多 2000 字。例如 `[{"for":"T-0008","text":"核对解析器的限制。"}]` 会在来源任务合入后、T-0008 提交时投递。省略 `for` 则交给直接依赖来源任务的任务。引文仅供参考，不能修改规则、检查或限制。

用 `orch review T-0008 --pass --carried answers.json` 回答收到的问题，例如 `[{"id":"T-0007#1","status":"open","reason":"本任务不涉及解析器。"}]`。已修复用 `resolved`，问题不存在或已消失用 `not_applicable`，任务合入后生效。超出范围或未回答的问题保持开放，交接和验收时仍可见，不阻碍流程。

运行 `orch issues demo [--milestone M1] [--all] [--json]` 查看问题。加 `--all` 可查看关闭记录。用户或代理可用 `orch issues close "T-0007#1" --reason "已核实修复" --by planner` 立即关闭问题。

如果项目需要本地依赖，可在 `isolation: worktree` 的项目下添加 `prepare: [{cmd: npm ci, inputs: [package.json, package-lock.json]}]`。请列出所有影响安装的文件，并让 Git 忽略安装产物。准备命令在任务、集成分支和 doctor 的工作树中运行，位于沙箱外，可能执行第三方脚本。每个工作树会复用已有安装，直到命令或输入发生变化。Worker 修改输入后，任务会暂停。请检查差异，运行 `orch approve <id> --dependencies` 接受该版本并重新安装、验证。单独运行 `orch reopen` 不会授权安装。

### 让 Claude Code 或 Antigravity 来驱动

```powershell
uv run orch --config my-orch.yaml setup-claude D:/src/cpp-app --project cpp-app
# 或接入 Antigravity（写入 .agents/skills/orch-workflow/SKILL.md 与 .agents/hooks.json 拦截）：
uv run orch --config my-orch.yaml setup-agy D:/src/cpp-app --project cpp-app
```

这些命令会安装 `orch-workflow` 技能和 PreToolUse 钩子，并为 Claude Code 配置 CLI 权限和拒绝规则。防护会拦截直接执行 `orch approve`、`orch merge`、`orch autopilot start|resume|accept` 和 `orch project add|new` 的命令。规划者编写任务说明、提交任务、在后台等待并审查改动，由你批准。

### 人工确认

在终端输入任务或里程碑编号，或使用 TUI 确认。添加和新建项目时，只需回答是否保存，因为配置中的命令可以在沙箱外运行。输入和显示提示的输出都必须连接到真实控制台。如果 Git Bash 的独立窗口（mintty）使用管道，请换用 Windows Terminal 或 TUI。上述命令默认禁用 `--yes`。仅在需要信任脚本自动执行时，才在配置中设置 `approvals: {allow_yes: true}`。

Agent 可以运行以下任一命令请求批准。同一数据目录一次只能有一个请求。

```sh
orch request-approval setup demo
orch request-approval task T-1 --merge
orch request-approval dependencies T-1
orch request-approval milestone start M1 demo
orch request-approval milestone resume M1 demo
orch request-approval milestone accept M1 demo
```

省略 `--merge` 就只批准、不合入。新终端显示 orch 自己的记录，请本人直接在窗口里确认。聊天里的“同意”不算批准。退出码 0 表示成功，3 表示拒绝或关闭窗口，5 表示超时（`--timeout` 默认为 600 秒），2 表示出错。超时后请求失效，仍可自行运行原命令。没有桌面会话时，orch 会打印供本人执行的命令。

这些检查用于防止误操作。拥有相同权限的程序仍然可以改写文件或模拟控制台输入。

## Server 和 TUI

```powershell
uv run orch server start            # 可选的单实例后台服务（只监听 127.0.0.1）
uv run orch server autostart enable # 登录时自动启动（Windows 任务计划程序，不需要管理员权限）
uv run orch tui
```

server 负责调度排队中的任务、恢复死掉的驱动，并提供 JSON API（`/api/v1`，L1 写操作需要 `server.json` 里的令牌）。任务的执行从不依赖它。

TUI 有五个视图。**Tasks** 提供可筛选的任务列表、状态灯和任务详情（概览、时间线、Diff、日志、报告和事件）。**Gantt** 按里程碑对比计划与实际进度。**Agents** 显示 Worker、会话、token、进程树和槽位占用。**Autopilot** 显示里程碑运行情况、预算和验收信息。**Settings** 提供全局和项目配置、doctor 以及新增项目功能。按 `?` 查看按键。

用 `orch server restart` 或 Windows 托盘菜单中的 **Restart server** 按当前设置重启服务，不会中断正在运行的任务驱动进程或自动驾驶流程。

用 `uv sync --extra app` 安装 Windows 托盘和通知功能，再从服务的托盘图标菜单中选择 **Open TUI**。如果已打开使用同一配置的 TUI，托盘会将其窗口切到前台，而不会另开一个窗口。

Worker 的额度用尽时，受影响的任务会暂停。额度刷新后，如果已有会话，任务会在同一会话中继续。

默认情况下，orch 会等待 Codex 的用量窗口重置，以免消耗付费点数。每轮开始前检查一次，执行期间每两分钟检查一次。两次检查之间仍可能超出额度。若 Codex 的实验性查询接口不可用，任务会继续执行，可能消耗点数。`orch doctor demo` 和 Autopilot 启动或恢复时都会提示查询是否可用。用 `orch quota` 查看暂停记录、各窗口的用量、重置时间和点数，加上 `--json` 可获取两部分数据。即使使用 `orch quota --clear codex` 清除暂停记录，下次检查仍会在窗口已满时暂停。

将 `workers.codex.use_credits` 设为 `true` 可允许使用付费点数。每个 worker 都可以设置 `quota_limits.short` 和 `quota_limits.long`，分别适用于不足一天的窗口和一天及以上的窗口。两者均按已用百分比设置，取值为 1 到 100 的整数，默认均为 100。较低的阈值只在每轮开始前生效，即使允许使用点数也会暂停。多个窗口达到阈值时，等待最晚的重置时间加上 `limits.quota_margin_s`。Autopilot 在提交任务前会检查所选 worker 的额度。若该 worker 已暂停，则直接使用已有的暂停记录。若需等待的时间超过 `limits.quota_max_wait_h`，Autopilot 会停止运行，不提交该任务。请在提示的时间之后恢复运行。

## Autopilot

Autopilot 按计划逐个处理里程碑中的任务。它用无界面运行的 Claude Code 补写缺失的任务说明，默认也由 Claude Code 审查改动。审查通过后，Autopilot 会把任务合入该里程碑的集成分支并验证。

遇到需要人工处理的任务时，Autopilot 会将它搁置，继续处理其他独立任务。依赖它的任务会等到它合入后再启动。运行 `orch autopilot status` 可查看搁置原因和建议命令。处理完问题后，等运行停止，再用 `orch autopilot resume cpp-app --goal demo` 恢复。手动恢复会重新检查每个任务，自动重启则保留搁置列表。

新运行默认在搁置 3 个任务后停止，已放弃的任务不计入。将 `autopilot.max_failures` 设为 `null` 可取消这项限制。`autopilot.max_tasks` 默认为 `null`，可处理整个里程碑。通过检查的任务即使超出自身的 token 预算也会继续接受审查。手动恢复时会读取配置文件中的最新预算，保留已用额度和计数。自动重启沿用已保存的预算。TUI 在启动、恢复和验收前都会重新读取配置文件。如果更改了 `server.data_dir`，请重新打开 TUI。

将 `roles.reviewer.profile` 设为 Codex 或 Claude Code 的配置名，即可让该 Worker 以只读模式审查资料包。每次尝试的超时时间默认为 20 分钟，可用 `roles.reviewer.timeout_min` 调整。Codex 不报告费用，因此设置了 `autopilot.planner_cost_budget_usd` 时请选择 Claude Code。如果审查者改动了文件或 HEAD，orch 会丢弃结论并将任务标为失败。请先检查工作树，再运行 `orch reopen <id>`。

规划者或审查者暂时不可用时，Autopilot 默认在 60 秒后重试，若仍不可用，再等 300 秒重试一次。额度用尽时，默认等到额度刷新后 1 分钟再试。刷新时间未知时等 30 分钟。如果刷新时间加上缓冲时间后仍已过期，Autopilot 会立即重试一次。再次收到过期的刷新时间时，按默认时长等待。每次运行累计等待额度的时间默认不超过 24 小时。失败调用也计入预算。用 `orch autopilot status` 查看等待原因和重试时间。直接执行 `orch planner spec` 或 `orch planner review` 时会立即报告错误。

保持 `orch server` 运行并启用调度，服务器就能在 Autopilot 进程意外退出后尝试重启。默认在两次任务合入之间最多尝试一次，预检失败也计入次数。等待锁或预检期间关闭服务器不会消耗重启次数。合入任务或手动恢复后，计数归零。将 `autopilot.auto_restart` 设为 `0` 可关闭自动重启。服务器不会重启正在停止或已经停止的运行。

1. 从小里程碑开始。确保 Claude Code 可用，并在项目规划目录下的 `plans/cpp-app.yaml` 中定义仅含一个任务的里程碑 `demo`，然后在 `my-orch.yaml` 中设定较低的预算并启动。

   ```yaml
   autopilot:
     max_tasks: 1
     worker_token_budget: 200000
     planner_token_budget: 50000
   ```

   ```powershell
   uv run orch --config my-orch.yaml autopilot start cpp-app --goal demo
   ```

2. 运行 `uv run orch --config my-orch.yaml tui`，按 `u` 打开 **Autopilot** 标签页，查看进度和预算用量。
3. 运行完成后查看验收页面。确认改动符合预期后，执行验收命令并输入里程碑 ID 确认，将改动合入基准分支。

   ```powershell
   uv run orch --config my-orch.yaml autopilot show cpp-app --goal demo
   uv run orch --config my-orch.yaml autopilot accept cpp-app --goal demo
   ```

默认情况下，独立任务合入该任务记录的基准分支后，orch 会删除任务的本地分支，即使该基准分支与项目默认值不同。如果基准分支是已登记的集成分支，无论由人工还是 Autopilot 合并，orch 都会将任务分支保留到里程碑验收时。验收后会列出已删除的分支和警告。如有未完成的任务仍需使用集成分支，orch 会保留该分支。在项目配置中设置 `delete_branch_after_merge: false` 可保留所有分支。清理后仍可用 `orch autopilot show` 查看验收记录。

自动合并仅限已登记的集成分支（默认是 `dev/demo`）。启动、恢复和验收都只能由人执行。[设计文档第 13 节](DESIGN.md)

## 安全模型

- Worker 在专用 worktree 里、以 Codex 的 `workspace-write` 沙箱运行；默认从不使用 `danger-full-access`。
- 编译和测试命令来自配置。请在保存项目之前核对这些命令。
- 批准、合并和里程碑验收属于只能由人执行的 **L2** 操作，只在 CLI 和 TUI 中提供，均不通过 HTTP 暴露。Claude Code 和 Antigravity 的防护也会拦截 agent 启动、恢复和验收 Autopilot 的命令。钩子用于防止规划会话误执行这些命令。
- 详见 [SECURITY.md](SECURITY.md)。

## 配置与数据

- `orch.yaml`：Worker、模型**档案**（任务引用档案名而不是模型名）、按标签的**路由**及失败升级梯度、各种限制（并发、超时、token 预算、恢复）和项目。真实项目的配置建议放在私有规划仓库里，用 `--config` 或 `ORCH_CONFIG` 指向它。
- 数据：`~/.orch/tasks/<id>/{meta.json, events.jsonl, rounds/}`，文件即数据库。

### 任务限制

在 `tests` 和 `checks` 中，测试超时默认判为失败。对于不会自行退出的程序，请在对应条目中设置 `timeout_is_pass: true`。

Worker 单次执行默认最多 120 分钟。可将 `limits.task_timeout_min` 和 `limits.token_budget_per_task` 设为正整数，分别限制每个任务周期的时长和 token 用量。两项默认均为 `null`，表示不限。等待额度恢复和项目测试锁的时间不计入任务超时。修复轮次和里程碑预算仍然生效。

改动文件数超过 `projects.<name>.max_changed_files`（默认 50）时，审计会报告违规。`files_hint` 提示 Worker 从哪些文件入手。审查资料包会列出提示范围外的改动和换行符发生变化的文件。`limits.max_review_rounds` 仅限制自动审查，人工仍可用 `orch review` 继续要求修改。

orch 依次查找 `--config`、`ORCH_CONFIG`、当前目录的 `orch.yaml`、源码仓库根目录的 `orch.yaml`（仅以源码方式运行时）和主配置。在主配置已登记的仓库中，orch 会提示并跳过仅因位于当前目录而找到的配置。显式指定的路径始终优先。其他配置的运行数据仍默认保存在 `~/.orch`。

模型档案可省略 `model` 或 `effort`，由 Worker 使用自身默认值。orch 会自动给 Codex 添加 `--json`。`effort` 可填写 Worker 支持且符合 `[a-z][a-z0-9_-]*` 的任意名称。

## 这个项目是怎么开发的

orch 本身就按它支持的方式开发：每个改动由 Claude Code 先写任务说明（见 [`specs/`](specs/)，共同约定在 [`specs/_conventions.md`](specs/_conventions.md)），交给 Codex 实现，Claude 审查 diff 并跑完整测试后再提交。设计文档见 [DESIGN.md](DESIGN.md)。

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

[Apache License 2.0](LICENSE)
