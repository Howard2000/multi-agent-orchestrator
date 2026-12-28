# orch 设计

> **orch 是 AI 编码 Agent 与人之间的协作规则层：Agent 提交成果，orch 核实证据并执行规则，人保留最终决定。**
> 本地运行，与厂商无关，不修改项目文件。目前主要的用法是 Claude Code 规划和审查、Codex 改代码；两个角色都可以换。具体项目的配置与规则放在它自己的私有目录，不进本仓库。

---

## 定位与取舍（2026-12-25）

每个新想法先过这一页。

### 解决什么

再强的模型也有四件事不能自己做主，orch 只负责这四件：

| | 为什么不能靠模型自己 | orch 提供 |
|---|---|---|
| **信任** | 不能给自己验收 | 沙箱外的检查、每轮审计、换人审查 |
| **权限** | 能力强不等于有权决定 | 人的批准、预算、受保护的路径与分支 |
| **共享** | 看不到别人在做什么 | 隔离的工作树、资源锁、任务依赖、集成分支 |
| **延续** | 会话会结束，厂商会更换 | 任务状态、事件记录、交接资料、断线恢复 |

范围是**跨厂商、跨时间、和人之间**的协作。同一家模型内部怎样分派子任务，交给厂商自己。

### 和同类工具的区别

任务队列、工作树、沙箱、审计，已有同类工具也在做，orch 不和它们比功能多少，只守住四点：

- **Windows 原生**：不需要 WSL。
- **轻量**：核心小，一个人能看懂；项目文件不受影响。
- **不同厂商互相检查**：审查在合入之前，不在之后。
- **人按里程碑验收**：任务自动进集成分支，主分支只由人合入。

真实项目试跑（§15）要验证这四点是否真的有用。如果没有，就重新考虑方向，而不是继续加功能。

### 一个功能该不该做

先问：**是因为模型不够聪明才需要，还是因为这件事不能由模型自己来做？**

| 答案 | 怎么处理 |
|---|---|
| 不能由模型自己来做 | 核心，写进 orch |
| 模型暂时做不好 | 尽量不做；必须做就做薄，随时能删 |
| 各个项目不一样 | 交给项目配置，或项目自己的检查 |
| 别的工具已经做得好（IDE、代码托管平台、Agent 管理工具） | 留接口，不重做 |

通过这一问之后，还要满足三条，防止功能越积越多：

1. **先有真事，再做功能**：说得出在真实使用中哪一次因为缺它而出了问题。“别人有”“以后可能用到”不算。违反“写死”三条底线的漏洞除外，发现就修。
2. **加之前先看能删什么**：能替换旧功能就替换，不并存两套。新增配置项要说明为什么一个固定的默认值不够。
3. **没用上就删**：试跑后没用到的功能列出来，由人决定去留。

### 写死，不可配置

- 不以 Agent 的自述作为通过的依据。
- 每一轮都审计。
- 合入主分支、放宽规则、增加预算，只能由人决定。

其余限制只保留两类：**资源互斥**和**防失控**。猜测“正常任务应该多大”的限制不保留。

### 谁写的，就换另一家来看

代码、任务说明和整个里程碑，都应由与作者不同厂商的模型检查。意见不一致时看证据，不投票；仍有分歧就交给人。现在只做到了代码这一层，其余见 §16。

### 现有功能怎么看

| 功能 | 判断 |
|---|---|
| 检查、审计、批准、集成分支、资料包、恢复 | 核心，继续投入 |
| 按标签选模型、失败后升级模型 | 会贬值，不再扩展 |
| 自动识别项目类型的固定规则 | 会贬值，改由 Agent 提议、人批准（§17） |
| 各种错误格式的解析 | 够用即可，不再增加 |
| 提示词里的做事技巧 | 尽量少写，只留规则 |
| 自带界面 | 只做批准和查看 |

“不再扩展”不等于现在就删除。

### 不做

内置的 Git 流程模板、向量库与长期记忆、多模型投票、Agent 之间的自由对话、替人批准。

---

> [协作改进提案](docs/coordination-kernel/README.md)（提案，未采纳）。现行设计以本文为准，提案不改变默认任务流程、命名、存储或路线图。

---

## 0. 已实测的事实（2026-11，Windows + codex-cli 0.167，设计依据）

| 事实 | 对设计的影响 |
|---|---|
| Codex 可经自定义 `.cmd` wrapper 调用（例如设 `CODEX_HOME`、自定义 `model_provider` 后 `%*` 透传）；codex-cli 0.167.0 | Worker 统一经配置的 wrapper 调用（默认 `codex`） |
| 可用模型因 provider 而异，同一 provider 下多个型号的能力/成本档位往往不透明 | 配置里做 model profile；**档位靠本工具的评测数据来定**（M4） |
| `-m <model>`、`-c model_reasoning_effort=<low|medium|high|xhigh>`、`-c sandbox_mode=<...>` 可逐次覆盖；`exec resume <id>` 不支持 `-s`，用 `-c sandbox_mode=` 统一 | 调用参数生成器统一用 `-c` |
| `.cmd` 会被 cmd 二次解析，提示词含 `& | < > "` 会坏；`exec` 末尾传 `-` 从 stdin 读提示词 | **提示词一律走 stdin，UTF-8 无 BOM** |
| `-o <file>` 输出最终消息；日志首部有 `session id: <uuid>`；有 `--json` 事件流 | 用 `--json` 做实时监控，`-o` 做最终报告 |
| 部分企业环境有透明加密：msys/Git Bash 读源码得到密文；PowerShell / git.exe / Python / Codex 读到明文 | 编排器用 Python/PowerShell/git.exe 读写，不依赖 msys 工具处理目标仓库源码 |
| Codex `workspace-write` 沙箱内（已是 `[windows] sandbox="elevated"`）MSBuild 失败：`CL` 任务 FileTracker 初始化 `E_ACCESSDENIED`，`TrackFileAccess=false` 无效；同命令沙箱外成功 | ~~编译不交给 Codex~~ → 根因已查明，见下一行 |
| **根因（2026-11-06 复现）**：Windows 沙箱命令以独立本地账户 `CodexSandboxOffline` 运行，但 `TEMP/TMP` 仍指向当前用户目录，沙箱账户无权写入。最小 C++ 工程：默认 TEMP → MSB4018；**把 TEMP/TMP 指到工作区内 → 沙箱内编译成功**；以此环境启动的真实 `codex exec` 轮次也能自行编译成功。`codex sandbox -- <cmd>` 可零 token 复现沙箱环境 | 编排器启动 Worker 时把 TEMP/TMP 设到 worktree 内的临时目录；"谁来编译"做成可配置（见 §3），用 `codex sandbox` 做零成本环境探测 |
| Claude Code auto mode 会拦截"创建以 danger-full-access 运行的 agent"的脚本（Create Unsafe Agents） | 默认保持沙箱；Claude Code 只调用编排器 CLI，并为其加显式权限规则 |
| `--json` 事件：首条 `thread.started.thread_id` 即 session id；token 在 `turn.completed.usage`（`input_tokens/cached_input_tokens/output_tokens/reasoning_output_tokens`）；config 中废弃项 `disable_response_storage` 每次产生两条 `type:error` 的 item（无害） | 解析层按 kind 归一化，忽略该告警 |
| `exec resume` 每轮重发整个会话上下文，但绝大部分命中缓存。**`turn.completed.usage` 是整个会话的累计值，不是单轮值**（2026-12-25 用 codex-cli 0.180 的会话文件核实；12 次续跑的累计值都只增不减）。按单轮换算，返工一轮平均约为首轮的 14%（1%～32%） | 计费口径为 input − cached + output。O-042 起每轮只计入比上一轮多出的部分；此前的记录在统计和报告里按同样方法换算，不改写。此前“修复轮次越多越贵”的结论由此而来，不成立；返工的主要代价是重跑检查和审查的时间 |
| Codex 沙箱以另一 Windows 身份运行：它在 `%TEMP%` 下创建的目录（如 pytest 的 `pytest-of-<user>`）普通用户无法访问；工作区内文件双方可正常读写 | 沙箱内产生的临时文件一律放在 worktree 内。反方向同理：编排器要交给沙箱读写的文件不能放在 `tempfile.mkdtemp`/`TemporaryDirectory` 建的目录里——Python 3.13+ 在 Windows 上把其 0o700 变成仅当前用户可访问的 ACL（实测沙箱 Errno 13），用普通 `mkdir` |
| **沙箱写权限按 Codex home 区分（2026-11-20 查明）**：Windows 沙箱用受限令牌运行命令，写入除普通 ACL 外还要求文件 ACL 授予令牌中的 capability SID；每个 `CODEX_HOME` 有自己的 SID（`<home>/cap_sid`，按 cwd / writable root 分配）。Codex 只在可写根目录上加可继承 ACE，**不传播到已存在的子项**——之后新建/被重写的文件才继承。实测：同一仓库里，桌面版 home 的 SID 缺失的 34/66 个文件恰好全部写入被拒（WinError 5，含在缺失目录下新建文件），换 CLI home 则全部可写。同机两个 Codex 安装（桌面版 + CLI）共用沙箱账户，但 SID 与凭据各自独立 | Worker 一律经配置的 wrapper（固定 `CODEX_HOME`）调用，不回退到其他安装；`orch doctor` 在沙箱内逐个探测已跟踪文件的可写性并给出修复提示（R-04）；R-03 的 `whoami` 预检测不到这类问题 |
| 真实 C++ 项目源码编码混杂：ASCII 为主，UTF-8 有/无 BOM 并存，另有少量非 UTF-8 历史文件 | 统一按 UTF-8 处理；standing rules 要求保留原 BOM；diff/patch 按字节处理 |
| 编译命令形如 VS MSBuild `<solution>.sln /p:Configuration=Debug /p:Platform=x64 /m /v:minimal /nologo`（v143 / MSVC 14.44） | project profile 的 build 步骤 |

---

## 1. 角色与职责

```
           ┌──────────────── 人（你）────────────────┐
           │ 提需求 / 最终批准合入                    │
           ▼                                          ▲
   ┌───────────────┐  orch submit/approve   ┌─────────┴────────┐
   │ Claude Code   │ ─────────────────────► │  Orchestrator    │──► Web 看板 (只读 + 少量操作)
   │ Planner/Review│ ◄───── 通知/报告 ────── │  (Python 守护进程)│
   └───────────────┘                         └──┬─────┬─────┬───┘
                                                │     │     │
                                  ┌─────────────┘     │     └──────────────┐
                                  ▼                   ▼                    ▼
                          Codex Worker(s)      Build/Test Runner     Reviewer (可选)
                          沙箱, 独立 worktree   确定性, 沙箱外         codex-auto-review
```

| 角色 | 实现 | 职责 | 不做 |
|---|---|---|---|
| Planner | Claude Code 会话 | 读代码、拆任务、写任务说明、审 diff、给返工意见、向人汇报 | 不直接改代码（小修除外） |
| Orchestrator | Python 程序 | 队列、状态机、worktree、调用 Codex、跑编译测试、自动回灌错误、审计、事件日志、看板 | 不做"判断"（判断交给 Agent/人） |
| Worker | Codex（经 wrapper） | 按说明改代码、根据编译/测试错误修复 | 不编译（沙箱限制）、不提交 |
| Build/Test Runner | 编排器内的子进程 | MSBuild、冒烟测试，结果结构化 | — |
| Auto Reviewer（可选） | `codex-auto-review` | 在 Claude 审查前做一轮机审，过滤明显问题 | 不替代 Claude/人审 |

---

## 2. 任务生命周期（状态机）

```
draft ─submit─► queued ─► preparing(worktree) ─► coding ─► checking（按顺序执行 checks）─┬─ok─► auto_review ─► awaiting_review
                                                   ▲                                   │                       │
                                                   │                       check_failed│                       │
                                                   └──── fixing ◄──────────────────────┘                       │
                                                         (自动 resume 回灌, ≤ max_fix_rounds)                  │
                                                                                                               ▼
                                   changes_requested ◄──── Claude 审查 ─────────────────────────── review_passed
                                   (resume + 意见)                                                       │
                                                                                                         ▼
                                                                                         awaiting_human ─approve─► merged
任意阶段：timeout / 超出轮次 / 超预算 / 审计违规 ─► failed（保留 worktree 供排查）；人可 abort ─► abandoned
```

- **fixing 循环是本设计的关键**：编排器拿到检查（编译、类型检查、lint、测试）的错误后，截取前 N 条去重错误（file:line + msg），自动 `codex exec resume <session> -` 发回，不经 Claude，零 Claude token。
- 每次状态迁移写一条事件（§6），看板据此渲染。
- **checking（O-024）**：每轮进入一次，按配置顺序执行检查，遇到第一个失败即停止并回灌；修复后从第一个检查重新开始。没有配置检查时跳过该状态。审计违规时不执行检查，直接进入 `awaiting_review`。旧状态 `building`/`testing` 只为读取旧任务保留，不再进入。
- 实测（首个项目 19 个任务）：`agent+verify` 下 Worker 在回合内自编译 10~30 次，编排器复核编译 100% 一次通过，fixing 几乎只由环境问题触发；返工主要来自审查打回，失败全部来自基础设施（驱动被杀、模型容量、沙箱凭据、文件占用）。

**驱动死亡与恢复（R-01）**：meta 记录驱动 `pid` + `pid_created`（防 PID 复用）、Worker 一产生 session 即落盘、驱动启动的子进程记入 `children`。`reconcile` 在每次调度前运行（驱动退出、submit、`orch serve` 定时、`orch wait`）：运行态但驱动已死 → 按身份校验杀掉残留子进程 → `failed (driver_died)`；每周期最多自动 reopen `limits.auto_recover_driver` 次（默认 1，走原地复核，记 `recovery` 事件），再死则停在 `failed` 等人处理。

**中断后的返工与安装（O-048）**：打回意见一直标为“待处理”（meta `review_pending`），直到有一轮 Worker 收到意见并成功结束；在此之前任务失败、换 Worker 或重开，都继续返工而不是只做复核。返工中驱动死亡同样计入 `auto_recover_driver`。安装依赖前先保存工作树快照，安装被强行中断且留下改动时，任务以 `prepare_interrupted` 失败并列出文件，人或 Agent 重开表示接受当前文件；集成工作树则停下，直到遗留文件被清理。停止进程只看最终状态（O-054）：进程已自行结束就算停止，最多等 5 秒，仍在运行才算失败。

**一个任务不拖住其他任务（O-057）**：恢复时逐个任务处理，某个任务出错只记警告并在本轮跳过它。旧的安装进程停不掉或无法确认身份时，任务以 `process_left` 失败并列出进程号，不自动重开；人或 Agent 处理后重开。

**不使用付费额度（O-049）**：账号有 credits 时，Codex 在窗口用满后不报错，直接改扣 credits。因此每轮开始前和运行中每两分钟，orch 用 `codex app-server` 查询一次用量（不花 token）；窗口用满就按下面 O-001 的方式暂停，刷新后继续同一会话。`workers.<name>.use_credits: true` 才允许使用 credits，`quota_limits.short/long` 可提前暂停。查不到用量时照常运行，由 `orch doctor` 和 autopilot 启动时提醒。运行中的那一轮最多约两分钟后停下，期间仍可能扣少量 credits；别的程序使用同一账号，orch 管不到。

**额度窗口暂停与续跑（O-001）**：Worker 的错误事件命中额度规则（内置：`usage limit`、`insufficient_quota`、`rate limit`、`too many requests`、`429`、`额度/配额/限额/限流/余额不足` 等；`workers.<name>.quota_patterns` 追加，`quota_builtin_patterns: false` 关闭内置）时，该轮算作额度轮而非失败/不可用：从报错中尽量解析刷新时间（`try again at 3:05 PM`、`in 2h 30m`、`Retry-After`、ISO/epoch、`3小时后` 等），解析不到则等 `limits.quota_default_wait_min`。编排器写 `<data_dir>/workers/<worker>.quota.json` 屏蔽该 worker（调度器不再给它派新任务），驱动原地等待（状态保持 `coding`/`fixing`，记 `quota` wait/resume 事件，等待不计入 `task_timeout_min`），刷新后 resume 同一会话继续；累计等待超过 `quota_max_wait_h` 才 `failed (worker_quota)`。`orch quota` 查看、`--clear <worker>` 手动解除。

---

## 3. 隔离与安全

1. **每任务一个 git worktree**：`<repo>\..\.orch-wt\<task-id>`，分支 `orch/<task-id>`，基于提交时的 HEAD。并行任务互不干扰；失败保留现场。
   - ⚠ 待验证：git 检出到新 worktree 的文件是否会被加密软件加密、VS/MSBuild 读取是否正常（git.exe 读到明文，推测可行）。
   - ⚠ 每个 worktree 首次全量编译耗时较长；可考虑 `/p:OutDir` 共享或预热。
2. **Codex 默认 `sandbox_mode=workspace-write`**，`--cd` 指向 worktree。`danger-full-access` 仅作为 profile 级开关，默认关闭。
3. **编译/测试在编排器进程中执行**（沙箱外），命令来自配置文件的白名单，不由 Agent 生成。
4. **审计**：每轮前后记录 HEAD 与所有 dirty 文件哈希；检测到 HEAD 移动、改了 `forbidden_paths`、改动超出 `max_changed_files` → 标记违规并停在 awaiting_review。审查通过不等于放行：只有人批准时才能放行列出的违规，放行绑定到具体内容（O-047）。
5. **从不自动合入**：`merged` 只能由人在 TUI 或 CLI `orch approve` 触发；合入方式默认"生成 patch / 分支，由人 merge"。
   - **必须由人亲手确认（O-041）**：批准、合并、autopilot 的启动、恢复和验收，以及添加项目，都要求输入和输出是真实的控制台；`--yes` 只在 `approvals.allow_yes: true` 时有效。Agent 用 `orch request-approval` 打开一个窗口，由人回答，结果以退出码返回。这是防误操作，不是安全边界。
   - **只执行批准过的命令（O-040）**：主配置里的项目，命令、沙箱和审计规则都要与人上次批准的值一致，否则什么都不启动，原因是 `commands_not_approved`。
6. **Claude Code 权限**：在新项目 `.claude/settings.json` 中只放行 `orch *` 命令；Claude 不直接拼 Codex 命令行。

---

## 4. 配置文件（`orch.yaml`）

```yaml
version: 1

server:
  host: 127.0.0.1
  port: 8765
  data_dir: ~/.orch            # 事件日志、任务元数据、报告

approvals:
  allow_yes: false             # true 才接受 --yes，供可信脚本使用（O-041）

codex:
  wrapper: codex                # 或自定义 wrapper 脚本路径
  # home: ~/.codex             # 仅用于显示会话文件路径；wrapper 内部设置 CODEX_HOME 时可指定
  common_args: [--skip-git-repo-check]   # --json 由 orch 自动加上
  prompt_via_stdin: true       # 必须：.cmd 二次解析
  encoding: utf-8
  env:                         # 可选：只注入该 worker 的子进程（run/resume/--version/sandbox），不改全局环境
    CODEX_HOME: ${ORCH_CODEX_HOME:-~/.codex}   # 值支持 ${NAME} / ${NAME:-default} 与开头的 ~
  quota_patterns: []           # 可选：额度错误正则，追加到内置规则（§2）
  quota_builtin_patterns: true
  quota_after: 2               # 连续多少条额度错误（中间无进展）即结束本轮
  use_credits: false           # 窗口用满时等待刷新，不使用付费额度（§2）
  quota_limits: { short: 100, long: 100 }   # 用到百分之几就不再开始新一轮；短窗口指不足一天

# 模型档案：任务说明里引用 profile 名，而不是直接写模型；model、effort 可省略，由 Worker 用自己的默认值
profiles:
  quick:   { model: gpt-6-astra,   effort: low }
  default: { model: gpt-6-astra,   effort: medium }
  deep:    { model: gpt-6-astra,   effort: high }
  max:     { model: gpt-6-astra,   effort: xhigh }
  review:  { model: codex-auto-review, effort: medium }

# 评测用：同一任务跑多个模型做 A/B（档位未知时用这个摸底）
ab_set: [ gpt-6-astra, gpt-6-sol, gpt-6.1-sol, gpt-6.1-terra, gpt-5.6-sol ]

# 路由：任务未指定 profile 时按规则选（首条命中任一 tag 的规则生效）
routing:
  rules:
    - { tags: [trivial, rename, format], use: quick }
    - { tags: [bugfix, feature], use: default }
    - { tags: [concurrency, deadlock, scheduler-core], use: deep }
  default: default
  escalate:                       # 失败升级
    after_fix_rounds: 2           # 连续 2 轮修不好编译 → 升到下一档
    ladder: [quick, default, deep, max]

limits:
  max_parallel_workers: 2
  max_fix_rounds: 4               # 编译/测试自动修复上限
  max_review_rounds: 3            # 只限制自动审查；人始终可以再打回
  turn_timeout_min: 120           # 用来结束卡死的进程
  task_timeout_min: null          # 不限；等待额度和测试锁的时间不计入
  token_budget_per_task: null     # 不限
  quota_default_wait_min: 30      # 额度报错里解析不出刷新时间时的等待
  quota_margin_s: 60              # 解析出的刷新时间再加的余量
  quota_max_wait_h: 24            # 单次驱动累计额度等待上限，超过 → failed (worker_quota)

projects:
  cpp-app:
    repo: D:/src/cpp-app
    base_branch: main
    worktree_root: D:/.orch-wt
    isolation: worktree           # worktree | in-place
    sandbox: workspace-write      # workspace-write | danger-full-access
    forbidden_paths: ["**/*.sln", "**/*.vcxproj", "**/*.props", "third_party/**"]
    max_changed_files: 50         # 防失控，不是任务大小的标准
    standing_rules: rules/cpp-app.md # 注入给 Codex 的固定规则（类型别名、不提交、编码等）
    build:
      cmd: >-
        "C:/Program Files/Microsoft Visual Studio/18/Community/MSBuild/Current/Bin/MSBuild.exe"
        Code/Build/App.sln /p:Configuration=Debug /p:Platform=x64 /m /v:minimal /nologo
      timeout_min: 20
      error_parser: msbuild       # 解析 "file(line,col): error CXXXX: msg"
      warning_baseline: .orch/cpp-app-warnings.txt   # 只把新增 warning 当问题
    tests:
      - name: smoke
        cwd: Code/Data           # 工作目录必须是 Data/（以实际目录为准）
        cmd: ../Build/x64/Debug/App.exe --headless
        timeout_sec: 120         # 默认超时即失败；不会自己退出的程序设 timeout_is_pass: true
        pass_if: { no_crash: true, log_forbid: ["Exception", "崩溃"] }
```

**查找顺序（O-038）**：`--config`、`ORCH_CONFIG`、当前目录的 `orch.yaml`、源码仓库根目录（仅从源码运行时）、主配置 `~/.orch/orch.yaml`（`ORCH_HOME` 可改位置）。仓库已登记在主配置时，忽略当前目录里的 `orch.yaml`，以免项目文件改变规则。只有一个项目匹配当前仓库时可以省略项目名。

**程序名（O-056）**：只在 `PATH` 的绝对路径中按 `PATHEXT` 查找，不查找当前目录，因此 `npm`、`codex` 可以直接写。

**检查列表 `checks`（O-023/O-024）**：`build` + `tests` 的通用替代，三者不能同时配置（`exclusive_tests` 也由每项的 `exclusive` 取代）。`build` 与 `tests` 继续支持，内部转换为同一个列表（编译在前，名为 `build`）。

```yaml
    checks:
      - { name: types, cmd: npx.cmd tsc --noEmit --pretty false, parser: tsc, timeout_sec: 300 }
      - { name: lint, cmd: npx.cmd eslint . --format json, parser: eslint-json }
      - { name: unit, cmd: npm.cmd test, exclusive: true }
```

- 字段：`name`（项目内唯一，`[A-Za-z0-9][A-Za-z0-9._-]*`）、`cmd`、`cwd`、`timeout_sec`（默认 600）、`parser`、`pattern`、`warning_baseline`、`timeout_is_pass`（默认 `false`，O-021 起 `tests` 也是）、`pass_if`、`exclusive`。
- `parser`：`none`（默认）、`msbuild`、`tsc`、`eslint-json`、`regex`。`regex` 须给出 `pattern`，命名组 `file`、`msg` 必填，`line`、`col`、`severity`、`code` 可选。解析出 error 即失败，即使退出码为 0。
- 回灌内容：有解析出的错误时给前 20 条；否则依次给结果摘要、新增 warning、stderr 末尾、日志末尾。
- 集成分支合入后的验证执行同一列表，同样在第一个失败处停止。
- `orch doctor` 对配置了 `checks` 的项目探测 `sandbox_checks`（沙箱内逐个执行，全部通过才为真），沙箱内不通过或跳过时再执行 `host_checks`。`validation: auto` 只在 `sandbox_checks` 为真时选 `agent+verify`；使用 `build`/`tests` 的项目仍看 `sandbox_build`/`sandbox_tests`。

---

## 5. 任务说明格式（Planner 产出）

`tasks/<id>.md`，YAML frontmatter + 正文：

```markdown
---
id: T-0007
project: cpp-app
title: 调度器释放时机提前一个周期
tags: [bugfix, scheduler-core]
profile: deep            # 可省略，走 routing
files_hint: [src/engine/Engine.cpp]
milestone: MS-sched        # 可省略；对应 plans/<project>.yaml（§12）
depends_on: [T-0005]     # 可省略；未合入的依赖会让 submit 拒绝入队
acceptance:
  - build: pass
  - test: smoke
  - 说明中列出的 3 个场景在日志里不再出现 "wait timeout"
---
## 背景
## 要改什么（函数/行号级）
## 不要动什么
## 验收标准
```

`acceptance` 中的 `check: <name>` 引用项目配置的检查：名称不存在时拒绝提交，报告按最后一轮列出 `passed | failed | not run`。其他条目（包括 `build: pass`、`test: smoke`）是给 Worker 和审查者看的自由文本。

---

## 6. 事件模型（监控与评测的唯一数据源）

每任务一个 `events.jsonl`，追加写；看板通过 SSE 订阅。

```json
{"ts":"2026-11-06T14:03:11+08:00","task":"T-0007","round":2,"type":"state","from":"checking","to":"fixing"}
{"ts":"...","task":"T-0007","round":2,"type":"check","name":"build","ok":false,"exit":1,"issues":[{"file":"src/engine/Engine.cpp","line":812,"code":"C2065","msg":"..."}],"error_count":1,"duration_s":143}
{"ts":"...","task":"T-0007","round":2,"type":"agent_turn","worker":"codex","session":"01a1...","profile":"deep","model":"gpt-6-astra","effort":"high","tokens_in":51234,"tokens_out":2210,"duration_s":96}
{"ts":"...","task":"T-0007","round":2,"type":"agent_event","kind":"command","cmd":"Get-Content ...","exit":0}
{"ts":"...","task":"T-0007","round":2,"type":"audit","head_moved":false,"changed":["src/engine/Engine.cpp"],"violations":[]}
{"ts":"...","task":"T-0007","type":"review","by":"claude","verdict":"changes_requested","comments":3}
```

事件类型：`state`, `agent_turn`（每轮 Worker 汇总）, `agent_event`（Worker 输出的细粒度事件，可采样）, `check`（每个检查结束时一条）, `audit`, `review`, `human`, `error`, `handoff`（生成交接记录，§12）, `lock`（项目测试锁，§7）, `recovery`（自动恢复，§2）, `issue`（人工关闭遗留问题，§14）, `quota`（额度窗口等待 `phase: wait|resume`，§2）, `planner`（规划者或审查者的一次调用）, `pack`（交给审查者或 Worker 的资料，§14）。

**旧日志兼容（O-022/O-026）**：旧名称 `codex`、`codex_event`、`build`、`test` 不再写入；读取时统一映射为 `agent_turn`、`agent_event`、`check`、`check`（`build` 的 `errors` 映射为 `issues`），不改写文件。API 的 `?types=` 过滤仍接受旧名称，返回新名称。失败原因 `codex_failed`/`codex_timeout` 改为 `worker_failed`/`worker_timeout`，旧日志中的原值保留。

---

## 7. 可视化监控（Web 看板）

技术（M2 定稿）：`orch serve` 用标准库 `ThreadingHTTPServer` 提供只读 JSON API + SSE + 静态页，不引入 Web 框架依赖；前端单页（原生 JS，无构建、无第三方库，时间线/甘特用内联 SVG 绘制，离线可用）。仅监听 127.0.0.1，校验 `Host` 头防 DNS rebinding，无 CORS。

- 数据源：只读 `~/.orch/tasks/*`（meta/events/rounds/reviews）与 `collect_progress`；SSE 由服务端轮询各 `events.jsonl` 的增量行推送。
- SSE 在调度计数变化时发送 `tick` 帧，帧无 `id`，续传令牌保持原值。
- **M2 看板只读**：abort/重试仍走 CLI；approve 永不进 Web（否则 Claude 可经 HTTP 绕过 CLI 的拦截）。后续若加写操作，须要求只有人能拿到的一次性确认码。

| 视图 | 内容 | 用途 |
|---|---|---|
| **任务看板** | 按状态分列的卡片：id、标题、profile、当前轮次、耗时、token、红/绿灯 | 一眼看全局 |
| **任务详情** | ① 时间线（状态迁移 + 每轮 Worker/检查/审查色块，横轴时间）② 当前 diff（worktree vs base）③ 最近一轮检查的错误表 ④ Worker 实时输出流 ⑤ 各轮 result.md ⑥ 审计结果 | 排查与审查 |
| **Agent 池** | 正在运行的 worker：PID、模型、effort、已运行时长、token、所在任务；可 abort | 资源与卡死监控 |
| **评测/统计** | 按 model×effort：一次编译通过率、平均修复轮次、平均耗时、平均 token、审查打回率、最终成功率；按 tag 拆分 | **回答"哪个模型/强度适合哪类任务"** |
| **项目甘特** | 按 milestone 分组的任务条：计划条（plan）与实际条（events）叠放，依赖连线，今日线；点击进任务详情（网页看板用内联 SVG，TUI 用字符条，数据同 `orch gantt --format json`） | 项目整体进度、延期与阻塞 |
| **告警条** | 超时、超预算、审计违规、连续失败升级 | 需要人介入时显眼提示 |

操作：M2 不提供（见上）。后续候选：abort、重试（可换 profile）、导出报告——均需二次确认；approve 合入不在 Web 提供。

**调度（M2）**：不强制常驻 daemon。`submit`/`review --request-changes` 只在运行中的 driver 数 < `limits.max_parallel_workers` 时立即启动，否则停在 `queued`/`changes_requested` 等待；每个 driver 退出时、以及 `orch serve` 每隔数秒，按创建时间 FIFO 拉起下一个可运行任务（依赖未合入的跳过）。拉起动作用数据目录下的锁文件串行化，锁持有者 pid 已死则视为过期。

**项目级并发与测试锁（M2-04）**：`projects.<p>.max_parallel_tasks` 限制同一项目同时运行的任务数（目标程序有全局单实例互斥等共享资源时设 1）；`exclusive_tests: true`（或检查项的 `exclusive: true`）只串行化编排器执行的检查，相邻的 exclusive 检查共用一次加锁（覆盖不到 Worker 在自己回合里启动的程序）。

**预算与恢复（M2-04）**：`tokens_billable` 始终累计真实用量（统计不区分环境/代码原因——编排器不做此判断）；`token_budget_per_task` 按周期限额（每次 submit / 返工 / reopen 重新起算），且只阻止"再花一轮"：超预算但编排器验证通过的回合照常进入 `awaiting_review`（标 `over_budget`）。`orch reopen <id>` 把 `failed` 任务（worktree 与会话仍在）放回队列，先不调用 Worker 直接复核当前 worktree，再按正常循环继续；是否属于环境原因由审查者判断。任务已批准但没能合入（冲突或合入前的检查失败）时，`reopen` 先撤回该批准提交并删除旧补丁，文件内容不变（O-027）；只有其父提交是任务原来的起点或已在目标分支上时才撤回，否则保持原样，由审计报告 HEAD 移动。

### 7.1 orchestrator server（M5 定稿，2026-11-20）

- **编排不依赖它**：每个任务仍由独立驱动（`orch _drive`）执行，驱动脱离启动者运行，server 退出/崩溃/关窗都不影响正在跑的任务；server 重启后从文件恢复全部状态。CLI 在 server 不在时全部可用。
- **职责**：监控全部项目、任务、agent 进程；常驻时每隔数秒 `schedule`（含 R-01 `reconcile`），消除"无人 wait 时驱动死亡无人发现"的空窗；配置 agent/wrapper、项目环境、doctor、规则、计划；`/api/v1` JSON + SSE；托盘图标显示"需要我处理"数量，`awaiting_review`/`awaiting_human`/`failed`/告警时发系统通知。
- **单实例**：启动写 `~/.orch/server.json`（pid、pid_created、端口、会话令牌）；已在运行时再次启动只唤出窗口。TUI/CLI 经此文件发现 server。
- **命令（M5-01）**：`orch server run|start|stop|status|autostart enable|disable|status`。`start` 以隐藏控制台脱离启动 `run --headless`，日志到 `<data_dir>/logs/server.log`；`stop` 写停止文件请求干净退出，超时只杀 server 自身 pid（绝不动驱动）；`autostart` 用当前用户的任务计划程序"登录时"运行 `pythonw -m orch.cli server start`（无控制台闪窗、无需管理员）。`orch serve` 保留为 `server run --headless` 的别名。现有 `/api/*` 同时以 `/api/v1/*` 提供，新增 `GET /api/v1/server`（运行状态与最近一次调度 tick）。
- `GET /api/v1/server` 的 `tick_count` 是自本次服务启动以来完成的调度次数，包含出错的调度。
- **操作层与写接口（M5-02）**：L1 操作（submit / reopen（可换 profile）/ abort / schedule）集中在 `orch/ops.py`，CLI、API、TUI 共用，事件记 `by`。写接口只在 `/api/v1/` 下、只接受 `POST` JSON：`Authorization: Bearer <server.json token>`、`Content-Type: application/json`、`Origin`（若有）须为本服务、64 KiB 上限。L2 路由不存在（测试保证）。
- **TUI（M5-03）**：左侧任务列表（状态灯：◆ 需要我处理 / ✕ 失败 / 运行中 = 绿色盲文点阵动画，按阶段区分：preparing `dots ⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏`、coding `dots3 ⠋⠙⠚⠞⠖⠦⠴⠲⠳⠓`、building `fill ⡀⡄⡆⡇⣇⣧⣷⣿⣶⣤⣀`、testing `bounce ⠁⠂⠄⡀⢀⠠⠐⠈`、fixing `dots2 ⣾⣽⣻⢿⡿⣟⣯⣷`，可关闭（退回 ●） / ◐ 排队 / ○ 草稿 / ✓ 合入；可按任务号/标题筛选、按状态组筛选、四种排序），顶部项目标签（含"全部"），右侧主区域标签页（概览/时间线/Diff/日志/报告/事件），底栏只显示当前状态可用的操作。server 在则经 API（L1 写带令牌），不在则直接读文件 + 本地 ops；**approve 始终在 TUI 进程内调用 `ops.approve`**，确认时须输入完整任务号（与 CLI 一致）。每个项目的筛选/排序/选中任务记在 `<data_dir>/tui-state.json`。M5-03a = 框架、列表、概览、操作；M5-03b = 其余标签页、项目甘特视图（项目标签下的视图标签 `Tasks | Gantt`，`g` 或点击切换；甘特默认铺满、左侧任务列表收起，`b` 展开/收起，两个视图各自记住；计划 `░` 与实际 `█` 叠放、颜色随状态、半格表示不足一天、依赖以 `⇠` 标注、按里程碑分组、日/周/月缩放，数据同 `orch gantt --format json`）、SSE、窄终端。操作栏、按键栏和设置提示栏中的提示均可点击，点击与按键调用同一个 App 动作并通过 `check_action` 检查，因此启用条件相同，帮助对话框由 `HELP_KEYS` 生成并覆盖所有按键绑定。
- **任务 / 会话 / agent（M5-04a）**：任务从提交到合入；通常只有 **1 个 Worker 会话**，所有轮次与返工都 `exec resume` 续用（仅无会话重启时新开）；**agent** = 某一轮正在运行的 Worker 进程（meta `children` 中 `role: worker`），由该任务的驱动进程拉起。TUI 视图标签 `Tasks | Gantt | Agents n/limit`：Agents 视图列出运行中的驱动与 Worker（模型/强度、会话、耗时、本周期 token、内存、当前动作、进程树）与槽位占用；概览里显示该任务的会话历史。
- `GET /api/v1/agents` 的每行包含 `turns`，从 `agent_turn` 事件提取最近 20 次 Worker 执行的轮次、计费 token、耗时与成功状态，按时间从早到晚排列。
- **配置编辑（M5-04b，计划）**：TUI 的 Settings 视图编辑全局与项目配置，用 `ruamel.yaml` 保留注释（`orch[tui]` 可选依赖），保存前用 `parse_config` 校验并显示前后对比；只在 TUI 进程内写文件，**不开 HTTP 写接口**（build/test 命令会被执行，等同代码执行权限）。写回规划仓库后默认不自动提交（显示未提交提示与"提交这次改动"按钮，可开启自动提交）。
- **形态**：`orch server`（托盘 + 按需打开 TUI 窗口：优先 Windows Terminal，退回 conhost，运行 `orch tui`）；`orch server --tui`（当前终端内）；`orch server --headless`（无界面）。`orch tui` 可连接已运行的 server。
- **运行身份**：登录后的普通用户进程（托盘 / 任务计划程序"登录时"），**不做 Windows 服务**——Codex 配置、凭据、沙箱都绑定当前用户，session 0/SYSTEM 下不可用。
- **无窗口**：所有后台进程用 `CREATE_NO_WINDOW`（不加 `DETACHED_PROCESS`），隐藏控制台由子进程继承；venv `python.exe` 是转发程序，`DETACHED_PROCESS` 会让真正的解释器和其下的 codex/git/MSBuild 各弹出可见控制台（实测）。
- **一套界面**：TUI（`orch[tui]` = textual，托盘 `orch[app]` = pystray，均为可选依赖）同时服务终端和窗口；现有只读网页看板保留作兜底。丰富 Web 以后按需做。
- **权限分级**：L0 只读；L1 普通写（submit/abort/reopen/retry、编辑任务说明/计划/配置、doctor）进操作层与 HTTP API（会话令牌 + CSRF）；**L2（approve/merge/mark-merged）只在 CLI 与 TUI**，HTTP API 永不暴露。TUI 需要交互式终端输入（Claude 的工具不具备），approve 前显示 diff 统计、轮次与审查结论并要求确认；CLI 仍由 deny 规则 + hook 拦截 Claude。系统级身份验证（Windows Hello）暂不做，需要时作为可选开关加入，并同时作用于 CLI。

---

## 8. Claude Code 接入

CLI（编排器提供）：

```
orch                                 # 当前项目概况
orch guide [--json]                  # 当前仓库的下一步，给任何 Agent 看（O-055）
orch init [--name N] [--base B]      # 登记当前仓库，不改仓库文件（O-040）
orch propose setup.yaml              # Agent 提议命令；只校验，不执行
orch request-approval task|dependencies|setup|milestone ...   # Agent 请求批准，由人在窗口里回答（O-041）
orch setup [--remove] / orch upgrade # 为本机 Agent 安装说明和防护 / 升级（O-039）
orch submit tasks/T-0007.md          # 入队，返回 task id
orch status [T-0007] [--json]        # 状态/摘要
orch wait T-0007 --until awaiting_review   # 阻塞到指定状态（Claude 后台运行，完成即通知）
orch report T-0007                   # 汇总：diff 统计、编译/测试结果、各轮 Codex 报告、审计
orch diff T-0007
orch pack T-0007 --for review          # 审查资料包：任务、规则、检查结果、diff（§14）
orch review T-0007 --request-changes comments.md   # 打回，编排器 resume Codex
orch review T-0007 --pass [--notes notes.md] [--open-issues issues.yaml] [--carried answers.json]   # 留下问题 / 回答收到的问题（§14）
orch issues <project> [--milestone M] [--all] [--json]   # 查看遗留问题
orch issues close T-0007#2 --reason "..." [--by NAME]   # 关闭一条，Agent 也可以执行
orch approve T-0007                  # 仅人用；Claude 不调用
orch approve --setup [project]       # 仅人用：批准项目的命令，然后运行 doctor
orch abort T-0007
orch progress cpp-app                 # 项目进度：计划 × 实际状态，下一个可开工任务（§12）
orch handoff cpp-app                  # 交接简报，供新的人/agent 接手
orch gantt cpp-app --format mermaid|csv|json [--dialect generic|jira] [-o file]
orch plan import plan.csv --project cpp-app   # 生成/更新 plans/cpp-app.yaml 与 draft 任务骨架
```

Claude Code 典型流程：读代码 → 写 `tasks/*.md` → `orch submit` → 后台 `orch wait` → 收到通知后 `orch report` / `orch diff` 审查 → `--pass` 或 `--request-changes` → 向人汇报，人点 approve。

新项目 `.claude/settings.json` 放行：`Bash(orch:*)`、`PowerShell(orch *)`（由 `orch setup-claude` 安装）。接入 Antigravity 时运行 `orch setup-agy <target> --project <name>`，写入 `.agents/skills/orch-workflow/SKILL.md` 与 `.agents/hooks.json`（`orch.agy_hook` 在 `PreToolUse` 返回 `{"decision": "deny"}` 拦截 L2/autopilot 启动命令）。

---

## 9. 技术选型与目录

- Python 3.11+（Windows 原生，subprocess 读写明文、UTF-8 可控），运行时依赖仅 `pyyaml psutil`（看板用标准库 HTTP 服务，见 §7）；可选 `orch[tui]` = `textual` + `ruamel.yaml`（保留注释地编辑 `orch.yaml`），只在 `orch/tui/` 内使用（开发环境的 dev 组也包含它，测试缺它时跳过）。
- 进程管理：`subprocess.Popen` + 读写线程（`proc.run_streaming`），stdin 写提示词；用 `psutil` 进程树（带创建时间校验）保证 abort 和驱动死亡清理能杀干净 codex/node/MSBuild 子进程；后台进程一律 `CREATE_NO_WINDOW` + 控制台 python。
- 存储：文件即数据库（`~/.orch/tasks/<id>/{meta.json,events.jsonl,rounds/r<N>.*}`）；统计时现读聚合。

```
src/orch/
  cli.py              # orch 命令（薄壳，调用 ops）
  ops.py              # L1/L2 操作层：submit/reopen/abort/schedule、approve/merge（L2 不进 HTTP）
  pipeline.py         # 单任务驱动：worktree → Worker 轮次 → 编译/测试 → 审计 → 报告
  scheduler.py        # 无常驻 daemon 的有界并发调度（FIFO、依赖、项目并发）
  recovery.py         # 驱动死亡 reconcile、自动恢复、手工合并识别
  launch.py           # 后台驱动/服务进程的启动参数
  home.py programs.py            # 配置查找与项目识别 / 按 PATH 查找程序
  confirm.py approval_request.py terminal.py   # 由人确认、批准窗口、打开终端
  onboarding.py guide.py         # 登记、提议、批准过的命令 / 下一步指引
  agent_setup.py upgrade.py      # 本机 Agent 的说明和防护 / 升级
  workers/            # Worker 适配层：codex.py（--json 解析）、antigravity.py（agy stream-json）、claude_code.py（实验）
  runner.py           # build/test 执行、MSBuild 错误解析
  worktree.py         # worktree 创建/清理、审计快照、合并（含 base 检出在其他 worktree）
  events.py states.py store.py   # 事件、状态机、文件存储
  config.py config_doc.py        # 配置加载 / 保留注释的编辑（ruamel，惰性导入）
  doctor.py project_setup.py     # 环境探测 / 新项目接入
  server_state.py web/           # orch server：单实例状态、HTTP API + SSE
  tui/                # textual 界面（可选依赖 orch[tui]）
  plan/               # 计划、进度、交接、甘特导出
  claude_setup.py claude_hook.py # 目标项目的 Claude 接入与 L2 拦截 hook
  agy_setup.py agy_hook.py       # 目标项目的 Antigravity 接入与 PreToolUse 拦截 hook
  assets/             # 网页看板静态文件、orch-workflow skill 模板
rules/example.md      # standing rules 示例（真实项目的规则放在其规划仓库）
```

---

## 10. 分阶段落地

**进度（2026-12-14）**：M1、M2、M3、M3.5 完成（0.1.0 / 0.1.1 已开源发布，之后在公开仓库开发；0.2.0 于 2026-12-11 发布，含额度暂停、托盘、Antigravity、Autopilot；0.2.1 于 2026-12-14 发布，修复共享状态文件并发读取与 Autopilot 标签页容错）；R-01…R-06 完成；M5-01…M5-05 完成（M5-05 托盘与通知 = O-002：托盘在 server 进程内，`orch[app]` 可选依赖）；O-001 额度窗口暂停续跑完成；M6 Autopilot：O-003 规划者适配器、O-004 集成分支策略、O-005 主循环与 CLI、O-006 TUI 面板与里程碑验收（`orch autopilot show/accept`，验收合入仅人可执行）已完成；O-015 Antigravity 接入完成；M4 统计完成（O-008 `orch stats`、O-009 打回归类 `--category/--lesson` 与 `orch rejections --append-rules`；2026-12-14 由 Autopilot 首次无人值守跑完整个里程碑并经人验收合入；profile/routing 回填待数据积累）。看板实现为标准库 HTTP 服务 + 无依赖前端（未采用 FastAPI/ECharts）。**路线图与计划日期**以 `ROADMAP.md` 和 `planning/plans/orch.yaml` 为准（orch 用自己规划自己）：界面打磨完成：O-010 状态动画（自下而上的阶段点阵、需要处理闪烁、选中行强调条）与 O-019 托盘聚焦已打开的 TUI 及重启 server，以及 O-011、O-012、O-018、O-020；O-013 项目地图已搁置。MS-neutral（O-022…O-026：Worker 中立的事件名、统一的 `checks` 列表、`checking` 状态、doctor 探测）与 MS-packs（O-028…O-030：审查资料包、遗留问题、可替换的审查者，§14）已于 2026-12-24 由 Autopilot 完成；O-027 修复批准后未合入任务的重开。MS-real（O-031…O-037，§15）于 2026-12-25 完成并验收，MS-fixes（O-021、O-042…O-045、O-047、O-049、O-050）于 2026-12-26 完成并验收。MS-fixes2（O-051，MS-fixes 整体审查发现的五个小缺口）于 2026-12-26 完成并验收。MS-recovery（O-054 已结束的检查进程不再让合并误报失败，O-048 返工和安装中断后的恢复，O-046 遗留问题的跟踪）于 2026-12-27 完成并验收；整体审查发现的一个缺口（一个任务无法恢复时会挡住所有任务）写成 O-057，排在 MS-onboard 最前。MS-onboard（O-057、O-056、O-038、O-041、O-039、O-040、O-055，§17）于 2026-12-28 完成并验收；整体审查发现的四个问题（确认期间内容变了不会发现、提议覆盖手动修改、关闭窗口误报为拒绝、安装脚本读错含中文的路径）写成 O-058，排在 MS-cross 最前。**0.3.0 的范围（2026-12-27 定）**：剩下 MS-cross（§16，说明和里程碑两处交叉验证），再用一个用完即弃的其他语言小项目从安装到验收演练一遍，然后发布。真实项目试跑移到 0.3.0 之后。这条线之外的功能（MCP、§15 的第二、三批、多个里程碑同时运行）等试跑后再定。

| 阶段 | 内容 | 验收 |
|---|---|---|
| M1 单任务闭环 | CLI + 状态机（无 daemon，前台跑）、worktree、Codex 调用、MSBuild 自动修复循环、审计、events.jsonl | 用一个小改动任务在首个真实 C++ 项目上跑通：编译错误被自动回灌并修好 |
| M2 看板 | 并发调度（M2-01）；`orch serve` 只读 API + SSE（M2-02）；单页看板：任务看板/详情/Agent 池/项目甘特/告警（M2-03） | 超过 `max_parallel_workers` 的任务排队并被自动拉起；跑任务时能实时看到状态、输出流、diff；甘特图与 `orch gantt` 数据一致 |
| M3 Claude 接入 | `wait/report/review` 命令、权限规则、审查打回循环（M3-01/02）；`orch-workflow` skill（M3-03）；项目进度与交接 `plan/progress/handoff`（M3-04）；甘特导出 mermaid·csv（generic/jira）与 csv 导入（M3-05） | Claude 从写任务到审查通过全程只用 `orch` 命令；新会话只读 `orch handoff` + skill 即可续做下一个任务 |
| M3.5 脱敏开源 | 首个项目的 profile/rules/脚本移出到其私有规划仓库，代码/测试/文档泛化，`scripts/check_public.py` 按外部 denylist 扫描；干净历史发布 | 扫描零命中，toy 示例可端到端跑通 |
| R 可靠性 | R-06 新状态 `approved`（已批准、未合入；依赖方仍等待 `merged`），单独的人工合并步骤（CLI `merge` 子命令 / TUI `m`，与 approve 同为 L2：hook 与 deny 规则拦截、无 HTTP 路由），每次合并记 `merge` 事件，server 调度时自动识别手工合并（`merged_via: detected`）并迁移旧的 `merged`+`merged: false` 记录；TUI 批准对话框在合并目标就绪时默认勾选合并。R-05 任务级 base 分支（frontmatter / `submit --base`，提交时记录并锁定，合入按记录的分支）、项目级 `merge_method`（merge-commit/squash/rebase/ff-only）、`branch_name` 模板、`delete_branch_after_merge`；推送/PR/多目标合并暂不做（合入由人在本地完成）；R-01 驱动死亡检测/清理/自动恢复；R-02 禁止按名杀进程（提示词 + 审计留痕）、模型容量类错误提前结束并退避/升级；R-03 开工前零 token 沙箱预检（`<wrapper> sandbox -- whoami`）与回合内沙箱失效识别；R-04 doctor 沙箱内逐文件可写性探测（capability SID 缺失，见 §0） | 杀掉驱动、模型满载、沙箱凭据失效三种场景都不需要人手工改 meta，且不空耗一整轮 |
| M4 评测 | 统计视图（按 profile × tag：审查打回率、每合入任务 token/墙钟、自编译次数）、打回意见归类回填 standing rules、routing 升级；同任务多 profile 并行 A/B 降为可选（成本高、样本小） | 得出各模型/强度的对比表，回填 `profiles/routing` |
| M5 orchestrator server | 见 §7.1。① server 骨架：单实例、`server.json`、`--headless`、定时调度+reconcile ② 操作层 + `/api/v1` L1 写接口 ③ TUI（监控、操作、配置、approve）④ 托盘 + 通知 + TUI 窗口、登录自启 | server 不在时编排照常；常驻时驱动死亡秒级发现；日常操作与配置不离开托盘/TUI |
| M6 Autopilot | 见 §13：规划者适配器（无界面 Claude Code）、集成分支策略（只自动合入登记的集成分支，检查通过后才移动分支）、autopilot 循环与停止条件、TUI 面板与里程碑验收；路线图 `planning/plans/orch.yaml` O-003…O-006 | 选定一个里程碑后无人值守完成；主分支只经人合入 |
| 之后按需 | 丰富 Web `orch-web`（同仓库独立包，预构建静态文件：可编辑甘特、项目接入向导、审查视图、统计图表） | — |

---

## 11. 待确认 / 风险

1. 有透明加密的环境：worktree 检出文件与加密软件的交互（§3.1），以及 Codex 写出文件的落盘形态是否合规（首个项目实测无影响）。
2. ~~冒烟测试判定~~ 已定（2026-11-09）：对不会自行退出、配置文件会覆盖命令行参数的程序，用项目自带的 wrapper 在数据副本中强制无界面、补齐运行时依赖、跑固定时长，只保证"能启动、初始化不崩溃"（无提前非零退出、无 crash dump、日志无禁止关键字）；业务行为由人在模拟环境验证。已知缺口：Debug assert 弹窗会被判为通过（已接受）。
   - 首个项目实测：worktree 检出 8 秒；沙箱内全量编译 ~110 秒；沙箱内冒烟通过 → `agent+verify`。
3. `--json` 事件格式随 codex-cli 版本变化，解析层要容错。
4. 各模型档位未知，M4 前先用 `default` 单 profile。
5. 是否允许 Codex 在某些 profile 下 `danger-full-access`（默认不允许）。

---

## 12. 项目进度、交接与甘特图

目标：换人或换 agent 后，只读仓库内文件即可知道"项目做到哪、为什么这样做、下一步做什么"。

**两层数据**
- 执行层：`~/.orch/tasks/<id>/`（本机、可丢），`events.jsonl` 仍是任务实际进度的唯一数据源。
- 进度层：进 git、长期、可共享，放在项目配置的 `planning_dir`（默认为配置文件所在目录；开源拆分后指向独立的规划仓库）：
  - `tasks/<project>/<id>.md` —— 任务说明。
  - `plans/<project>.yaml` —— 计划：里程碑与任务的计划日期、依赖。只写"计划"，不写状态。
  - `progress/<project>/<id>.md` —— 交接记录：approve 时由编排器确定性生成（diff 统计、轮次/token、各轮审查意见原文、最后一轮 Codex 报告、决策），已存在则不覆盖。"决策与原因"由 Planner 在 `orch review --pass --notes <file>` 时提供（审查时上下文最全，避免合入后无人补写）。生成时记 `handoff` 事件。

```yaml
# plans/cpp-app.yaml
project: cpp-app
milestones:
  - { id: MS-sched, title: 调度释放时机优化, due: 2026-11-30 }
tasks:                       # 计划条目；id 对应 tasks/<id>.md（可先于任务说明存在 → 状态 planned）
  - { id: T-0005, milestone: MS-sched, start: 2026-11-12, days: 2 }
  - { id: T-0007, milestone: MS-sched, start: 2026-11-14, days: 3, depends_on: [T-0005] }
```

`depends_on` 以任务 frontmatter 为准，plan 中的同名字段用于尚无任务说明的条目；两处冲突时 `orch progress` 报警告。

**实际进度由事件推导**（不手写状态）：实际开始 = 首次离开 `queued`；实际结束 = `merged`/`failed`/`aborted` 的时间；进行中的任务条延伸到当前时刻并按状态着色。无任务说明的计划条目显示为 `planned`。

**命令**（§8）
- `orch progress <project>`：计划 × 实际状态表，标出延期、被依赖阻塞、下一个可开工任务。
- `orch handoff <project>`：交接简报 = 进度摘要 + 最近 N 条 `progress/*.md` 的决策 + 进行中任务的当前状态；配合 `orch-workflow` skill，新会话即可接手。
- `orch gantt <project> --format ...`：
  - `mermaid` —— 写入/刷新 `plans/<project>.md` 中的 mermaid gantt 块，GitHub 直接渲染，零依赖。
  - `csv` —— UTF-8（带 BOM，便于 Excel 打开），日期 `yyyy-MM-dd`。`--dialect generic`（默认）列为 id, title, milestone, start, end, depends_on, state, actual_start, actual_end；`--dialect jira` 用 Jira CSV 导入向导可自动映射的列名（Issue Id, Summary, Issue Type, Status, Start date, Due date, Parent Id, Labels），里程碑导出为 Epic 行、任务以 Parent Id 挂到 Epic，依赖导出为 Blocks 链接列。飞书/Excel 用 generic。
  - `json` —— 看板（§7 项目甘特）与外部工具使用的同一份数据。
- `orch plan import <file>`：从 generic `csv` 导入计划（jira 方言导入后续按需），生成或更新 `plans/<project>.yaml`，对缺失的任务生成 `draft` 骨架 `tasks/<id>.md`（正文由 Planner 补全）；只导入计划字段，不覆盖实际状态。

**约束**：甘特/进度只是事件与计划的只读投影，编排器不据此改计划；唯一按计划自动推进的是显式启动的 autopilot（§13），它只读计划、不改计划。导出格式的解析/生成放在独立模块 `orch/plan/`，核心状态机不依赖它。

延后：MS Project XML（mspdi）导入导出，有实际需求时再做。

---

## 13. Autopilot：以里程碑为目标的无人值守（2026-12-10 定；O-003…O-006 已实现）

目标：人选定一个里程碑后离开；orch 依计划逐个完成其中的任务，把审查通过的改动合入**为该里程碑创建的集成分支**，人最后验收整个里程碑并合入主分支。路线图见 `ROADMAP.md`、`planning/plans/orch.yaml`（O-003…O-006）。

**流程**：`orch autopilot start <project> --goal <milestone>` → 从 `base_branch` 拉出集成分支 `dev/<milestone>`（登记在任务数据里）→ 循环：选下一个 ready 任务（依赖已合入集成分支）→ 无任务说明则由规划者编写（`base_branch` = 集成分支）→ 提交，照常走 Worker / 编译测试 / 审计 → 规划者审查（打回有上限）→ 通过后**编排器**先在集成分支的工作目录里做出合并结果并检查，全部通过才移动分支（O-044）；没通过则分支不动，任务记 failed 并搁置 → 下一个。全部合入后，分支的最终内容必须通过当前的检查，里程碑才算完成。里程碑完成或触发停止条件即通知人；人查看里程碑汇总（各任务改动、审查记录、测试，集成分支相对主分支的完整 diff）后**亲自**把集成分支合入主分支。

**规划者**：orch 按需调用无界面的 Claude Code（`claude -p`，一次一件事：写某任务的说明 / 审查某任务），输入为任务上下文，输出为结构化 JSON（说明正文或审查结论 + 意见）；不依赖交互会话，上下文不累积。审查者是可替换的角色，默认仍是 `claude -p`（§14）。规划者在 autopilot 中仍不能 approve/merge——合入集成分支是编排器依策略执行的确定性动作。

**合入原则的细化**：原则"从不自动合入"细化为——**自动合入只允许进入 autopilot 创建并登记的集成分支**；该分支不得是任何项目的 `base_branch`/受保护分支；合入主分支（或任何其他分支）仍只由人执行（L2，CLI/TUI）。

**安全阀**：里程碑 token 预算（Worker + 规划者分别计）、搁置任务数上限、任务数上限；审计违规、合并冲突或合并前检查失败时搁置该任务及依赖它的任务，其余继续（O-037）；额度窗口用尽则暂停并在刷新后继续（O-001）、人随时可在 CLI/TUI 停止。每一步记事件（新事件类型 `autopilot`），TUI 显示目标、进度、花费、停止原因；托盘通知（M5-05）。

---

## 14. 资料包与可插拔审查者（MS-packs，2026-12-24 完成）

完整设计与试验结果见 [docs/review-packs.md](docs/review-packs.md)，任务为 O-028…O-030。

**边界**：Agent 会话内的上下文（压缩、挑文件、缓存）由 Agent 自己管；orch 只管**交接**——每个交接点给下一个角色什么、当时给了什么。内容由程序从任务记录挑选，不调用模型摘要，不建向量库或长期记忆。

- **审查资料包**（O-028）：任务说明、standing rules、本轮检查与审计结果、上次意见、diff，与厂商无关，相同输入得到相同输出。作者的自我总结默认不包含（减少先入为主，不是保密措施）。diff 放不下时按文件取舍并列出省略的文件，不从中间截断。存档并记 `pack` 事件；`orch pack <id> --for review` 供人或外部 Agent 使用。
- **遗留问题**（O-029、O-046）：通过审查时可留下 `open_issues`，指明任务编号的一定送达该任务，未指明的送达直接依赖者；任务提交时确定一次。内容来自其他 Agent，只作参考，不能放宽任何规则。每条有编号 `<任务>#<序号>`，没有人关闭就一直显示在交接和里程碑验收中，但不阻碍任何流程。关闭方式有两种：收到它的任务在通过审查时回答 `resolved` 或 `not_applicable` 且已合入，或执行 `orch issues close`。“不在本任务范围内”应回答 `open`。状态由事件计算得出，不另外保存；编号同时绑定正文的哈希，旧回答关不掉改写后的问题。
- **可插拔审查者**（O-030）：`roles.reviewer.profile` 指向任意能只读运行的 Worker 档案，不配置则仍用 `claude -p`。审查前后比较 worktree 快照，有变化则作废结论并转为 `failed`，由 `reopen` 重新审计和检查。目前 Codex 和 Claude Code 可以担任，Antigravity 的只读模式实测通过前不允许。检验标准已达到：实现它没有修改状态机、任务管线和集成分支模块。

---

## 15. 接入真实项目（MS-real，2026-12-25 完成第一批）

完整设计见 [docs/real-projects.md](docs/real-projects.md)，第一批任务为 O-031…O-037，均已实现。本节与 §2–§13 不一致时以本节为准。

**原则**：自动化做得更多，底线不放松。不以 Agent 的自述为依据、每轮审计、只有人能合入主分支，这些写死，不可配置。

**限制的取舍**：只保留三类限制——原则、资源互斥、防失控。其余只是在猜测“正常任务应该多大”，予以放开。

- **准备命令**（O-031）：每个 worktree 自动安装依赖；Worker 改动依赖时停下，由人接受。
- **验证记录**（O-032）：内容、检查配置与依赖都相同时，不重复执行已通过的检查；里程碑最后一次合入总是完整执行。
- **按需检查与重跑**（O-033）：耗时检查只在任务要求时执行；不稳定的检查可重跑一次并如实标记。
- **预检与停止说明**（O-034）：启动前确认 Agent 和起点可用；每种停止都说明原因、日志和下一步命令。
- **有限的自动恢复**（O-035）：审查者的临时错误等待或重试；进程意外退出后由 server 接上一次；主动停下的运行不自动恢复。
- **放开任意的限制**（O-036、O-037）：调整或取消文件数、时长、token 等默认上限；一个任务卡住时搁置它和依赖它的任务，其余继续。

0.3.0 发布后在一个真实项目上试跑，再决定第二批（可写路径、命名资源、中途提问、在制品上限、Worker 提交）和第三批（适配器自描述）。

---

## 16. 交叉验证（MS-cross，2026-12-27 定；未实现）

设计见 [docs/cross-review.md](docs/cross-review.md)，任务为 O-052、O-053。

- 现状：代码由 Codex 写、Claude 审，已经换了一家；任务说明和整个里程碑还没有第二家来看。
- 方向：先补这两处，不给每个任务都加审查者。按标签给高风险任务加第二意见这次不做。
- 已有的试验没有证明两个审查者一起看**单个任务**比一个更好。
- 对**整个里程碑**的首次试验（MS-real，2026-12-25）结果明显：Claude 与 Codex 各找出 8 个问题，只有 2 个重合，合计 14 个，都属实。修复见 O-044…O-048，其中 O-046、O-048 在 MS-recovery 中完成。
- 第二次（MS-fixes，2026-12-26）：Claude 4 个、Codex 7 个，没有重合，都属实，但没有一个妨碍验收。值得现在修的写成 O-051。
- 第三次（MS-onboard，2026-12-28）：Claude 1 个、Codex 10 个，1 个重合。值得现在修的写成 O-058。
- 对**任务说明**的首次试验（O-044…O-046 的初稿）同样有效：Codex 指出的漏洞使合并方案从“先合并、失败再撤销”改为“先检查、最后才移动分支”。

---

## 17. 安装与接入（MS-onboard，2026-12-28 完成）

完整设计见 [docs/onboarding.md](docs/onboarding.md)，任务为 O-038…O-041、O-055 和 O-056。

- **装上就能用**：一行脚本安装，之后在任何目录直接运行 `orch`；配置在 `~/.orch`。PyPI 上的 `orch` 是别人的项目，安装和升级都指定我们的 wheel 地址。升级前要求关闭所有 orch 程序，因为占用文件时替换会损坏安装。
- **接入不改项目文件**：Agent 弄清项目情况并提出配置，人批准其中的命令后才会执行。
- **批准必须由人亲手确认**：Agent 只能请求批准，不能代替。
- **批准保存的是值本身**：规划目录的 `approved.json` 逐项比对，能说清改了什么，orch 新增字段也不会让所有项目停下。用 `--config` 指定的其他配置文件是用户自己的，不要求批准。
- **指引来自实际状态**：`orch guide` 只读取登记、批准和 doctor 报告，给出下一步，不改文件，也不运行检查。
- 图形安装程序、代码签名和 winget 在 0.3.0 之后再考虑。
