# 仓库、许可与 Windows 分发

> **提案，未采纳** · 独立选项 · 现行设计以 [DESIGN.md](../../DESIGN.md) 为准。[返回提案索引](README.md)

## 先决定边界

| 决策 | 建议 | 重新评估条件 |
| --- | --- | --- |
| Git 仓库与远端 | 继续使用现有仓库和 origin，保留历史、标签、议题及贡献记录。[命名候选](naming.md)待重评 | 出现互不兼容的独立产品、不同维护团队或单独的保密边界 |
| 公开程度 | 通用核心、事件格式、适配接口和脱敏示例继续 Apache-2.0。实验可以先留在本地 | 涉及真实项目资料、凭据、商业集成或私有评测的部分独立保存 |
| 实现语言 | 保留 Python，先验证用户无需安装 Python 的 Windows 便携版 | 便携版仍不能满足已量化的部署、资源或启动指标，且瓶颈已定位到运行时 |

当前远端已经公开，仓库带有 [Apache-2.0 许可证](../../LICENSE)。[许可第 2、4、6 条](https://www.apache.org/licenses/LICENSE-2.0)涉及已授予的版权许可、再分发条件和商标边界。改为私有不能撤销此前按许可授予的权利。分发时保留许可、适用的归属及修改说明，另行核对随包解释器和第三方依赖的许可证。公开内核与平台品牌是两个独立决定。

沿用 [贡献规范](../../CONTRIBUTING.md)。真实项目配置、个人路径、日志、密钥和评测数据留在仓库之外。公开仓库中的普通分支也公开。确需多人保密协作再增设私有仓库，不复制全部历史到第二个公开项目。发布前对跟踪文件和最终压缩包分别做隐私检查。

若以后改名，按 [GitHub 仓库改名说明](https://docs.github.com/en/repositories/creating-and-managing-repositories/renaming-a-repository) 更新远端地址、徽章、下载链接、Pages 及 Actions 引用，不复用原名。仓库、发行包、导入模块、可执行文件与配置目录可以独立迁移。没有名称迁移计划。

## 把依赖处理移到构建时

[pyproject.toml](../../pyproject.toml) 要求 Python 3.11+，核心直接依赖 psutil 和 PyYAML。TUI、托盘和开发测试有各自的依赖。目标是普通用户解压后即可运行基础功能，开发者继续使用 uv 与锁文件。Git、模型客户端、账户、编译器属于所选工作流的外部条件，按需检测，不能承诺所有任务脱离外部工具运行。

**若开展分发试验，先比较 Windows x64 目录式便携包。** 参考 [CPython 官方嵌入式发行版](https://docs.python.org/3.14/using/windows.html#the-embeddable-package)，将固定版本的解释器、匹配 ABI 的依赖、orch 模块和资源放在同一目录。构建机按锁定版本准备依赖，配置隔离的模块搜索路径。用户机器不运行 pip、uv 或联网下载。基本包提供 CLI 与本地服务，按需提供含 TUI 和托盘的完整包。

### 不能遗漏的启动路径

| 代码位置 | 验证重点 |
| --- | --- |
| [launch.py](../../src/orch/launch.py)、[autopilot.py](../../src/orch/autopilot.py)、[cli.py](../../src/orch/cli.py)、[tray.py](../../src/orch/tray.py) | 进程会通过解释器和 `-m orch.cli` 重启。确保控制台和无窗口子进程都能找到随包模块 |
| [claude_setup.py](../../src/orch/claude_setup.py)、[agy_setup.py](../../src/orch/agy_setup.py) | 持久化钩子引用解释器路径。解压目录移动后要能诊断失效，修复前需用户明确选择，不能悄悄放宽批准限制 |
| [doctor.py](../../src/orch/doctor.py)、[runner.py](../../src/orch/runner.py) | 探测脚本使用隔离解释器，命令可能以 `{python}` 引用解释器。区分内部解释器与目标项目的运行环境 |
| [内置资源](../../src/orch/assets/) | 在任意工作目录验证网页、样式、脚本与内置工作流资源能被找到 |

[PyInstaller 的运行时说明](https://pyinstaller.org/en/stable/runtime-information.html#using-sys-executable-and-sys-argv-0) 指出，冻结后 sys.executable 指向应用启动器。若选择冻结方案，应先将内部子命令、钩子和解释器调用分开，避免应用错误地再次执行自身。按[打包指南](https://pyinstaller.org/en/stable/operating-mode.html)先验证目录模式，再权衡单文件解压、启动和升级成本。

### 便携版验收清单

- [ ] 全新普通 Windows 用户，无系统 Python、uv、pip，无外网。在含空格与中文的目录解压，从另一个目录启动帮助、版本、任务查询、本地看板和服务启停。
- [ ] 缺少 Git 或指定 Worker 时，只阻止依赖它的操作，列清缺什么、如何修复。具备 Git 后，使用本地假 Worker 跑通交付、失败重试、取消、重启恢复与等待复核。无需 API 密钥。
- [ ] 验证托盘、钩子、子进程树退出、后台无弹窗、模块及资源定位。确认旧配置可读，更新失败可恢复，卸载不清除用户任务。
- [ ] 仅使用当前 `orch` 入口和已信任的配置。测试同名程序冲突时不覆盖现有文件，不误加载其他项目的配置。
- [ ] 检查构建清单、第三方许可、发布物摘要及来源。对比源码版和便携版的冷启动时间、常驻内存、压缩体积与端到端任务耗时。

### 何时考虑 Go 或 Rust

先固定任务事件、权限和适配协议，留出跨进程实现空间。若测量发现瓶颈在供应商 CLI、模型等待或外部测试，换语言不会消除该等待。若瓶颈集中在驻留调度、进程监管或分发约束，再用 Go 试做一个独立守护进程，或用 Rust 验证有明确资源约束的系统模块。以相同工作负载和故障案例对照 Python。只有收益足以覆盖跨语言维护、兼容和迁移成本时才扩大范围。
