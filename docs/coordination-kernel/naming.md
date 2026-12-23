# 候选名称与冲突排查

> **提案，未采纳** · 命名待定 · 现行设计以 [DESIGN.md](../../DESIGN.md) 为准。[返回提案索引](README.md)

截至 2026-12-21 的公开信息快照。**沿用 orch 和 `orch.yaml`，暂缓改名。** 此前偏好的三项名称均退回候选。没有注册域名、申请商标、占用包名或改动发布设置。

| 候选 | 暂缓理由 |
| --- | --- |
| ACK · Agent Coordination Kernel | AI 和云平台已有同名项目。协议中的 ACK 还表示收件回执，两种含义会让日志和文档难以检索。英国软件相关商标范围待查 |
| `coord` | 三个相近工具使用同名命令，子命令也有重叠，存在调用错误程序的风险 |
| `coord.yaml` | 同类项目已在用。即使只在当前目录发现，也不能据文件名直接信任配置并启动命令 |

若重新选名，先比较同领域检索结果、可执行文件冲突、配置误读、发行包归属与相关市场的商标风险。候选名称及迁移方案需另行决定。不要在代码、安装说明或配置发现逻辑中预先启用候选名。

## 当前入口与冲突证据

- **当前行为。** [现有 CLI](../../src/orch/cli.py) 使用 `orch`，先取 `--config`，再取 `ORCH_CONFIG`，否则查当前目录及源码仓库根目录的 `orch.yaml`。显式传入其他文件名时，内容仍须符合现有格式。
- **同名命令。** [DmarshalTU/coord](https://github.com/DmarshalTU/coord)、[amittell/coord](https://github.com/amittell/coord) 及 [code-coordinator](https://github.com/JDonaghy/code-coordinator) 已使用 `coord`，部分子命令也相同。安装前检查命令解析顺序，发现冲突时保留已有程序，提示选择别名或使用完整路径。自动化固定已核验的程序路径，避免调用其他项目的初始化命令。
- **配置识别。** [greatminds](https://pypi.org/project/greatminds/3.1.0/) 也使用 `coord.yaml`。保持现有发现规则，不自动加载该文件。

## 项目与命令

| 公开用例 | 影响 |
| --- | --- |
| [Agent Commerce Kit](https://github.com/agentcommercekit/ack) | AI Agent 协议和组件已经使用 ACK，面向开发者，检索和对外介绍容易混淆 |
| [AWS Controllers for Kubernetes](https://aws-controllers-k8s.github.io/community/) 及其 [ackctl](https://aws-controllers-k8s.github.io/docs/ack-cli/) | 同时占用简称和拟议命令。不要引导用户安装 ackctl |
| [阿里云容器服务 ACK](https://www.aliyun.com/product/ack/) | 国内云原生与基础设施搜索中有直接同名 |
| [ack 搜索工具](https://beyondgrep.com/) 与 [Homebrew 公式](https://formulae.brew.sh/formula/ack) | 安装名和 PATH 中的命令会冲突，不建议将 ack 设置为全局命令 |
| [Cairn](https://github.com/anzy-renlab-ai/Cairn) 和 [Strata 设计讨论](https://github.com/ToddHebebrand/strata/blob/main/docs/superpowers/specs/2026-07-13-multi-agent-coordination-kernel-design.md) | 同领域已使用 multi-agent coordination kernel 描述架构，全称也有描述性 |

本轮 GitHub 仓库名检索未见完全同名的 `agent-coordination-kernel` 仓库。全局搜索和特定账号下的名称可用性是两件事。仓库和包名留待发布时单独核验。

## 域名

按 [IANA RDAP 名录](https://data.iana.org/rdap/dns.json) 选择服务，读取公开域名记录。下面的链接可复查，结果可能随时间变化。

| 结果 | 名称 |
| --- | --- |
| RDAP 返回记录 | [ack.com](https://rdap.verisign.com/com/v1/domain/ack.com)、[ack.net](https://rdap.verisign.com/net/v1/domain/ack.net)、[ack.org](https://rdap.publicinterestregistry.org/rdap/domain/ack.org)、[ack.dev](https://pubapi.registry.google/rdap/domain/ack.dev)、[ack.app](https://pubapi.registry.google/rdap/domain/ack.app)、[ack.ai](https://rdap.identitydigital.services/rdap/domain/ack.ai)、[ack.io](https://rdap.identitydigital.services/rdap/domain/ack.io)、[ack.run](https://rdap.identitydigital.services/rdap/domain/ack.run) |
| 相近拼写已有记录 | [ackcore.com](https://rdap.verisign.com/com/v1/domain/ackcore.com)、[ackernel.com](https://rdap.verisign.com/com/v1/domain/ackernel.com) |
| RDAP 返回 404 | [ackkernel.dev](https://pubapi.registry.google/rdap/domain/ackkernel.dev)、[ackkernel.com](https://rdap.verisign.com/com/v1/domain/ackkernel.com)、[ackkernel.org](https://rdap.publicinterestregistry.org/rdap/domain/ackkernel.org)、[ackkernel.ai](https://rdap.identitydigital.services/rdap/domain/ackkernel.ai)、[ackcore.dev](https://pubapi.registry.google/rdap/domain/ackcore.dev)、[ackernel.dev](https://pubapi.registry.google/rdap/domain/ackernel.dev)、[agentcoordinationkernel.com](https://rdap.verisign.com/com/v1/domain/agentcoordinationkernel.com) |
| 仅有 DNS 线索 | [ack.sh](https://dns.google/resolve?name=ack.sh&type=NS) 与 [ack.com.cn](https://dns.google/resolve?name=ack.com.cn&type=NS) 存在 NS 记录。[ack.cn](https://dns.google/resolve?name=ack.cn&type=NS) 返回 SERVFAIL，未核定其注册状态 |

404 只表示本次未取到域名对象。注册局保留、溢价、续费、商标风险仍需单独确认。ackkernel 连续两个 k，少写一个 k 的 .com 已有记录。即使可购买也不宜直接定为唯一主域名。

## 包名和可执行文件

下表基于公开包元数据请求。404 表示未返回对应项目，不能证明发布权。详见 [PyPI 命名限制](https://docs.pypi.org/project-management/choosing-a-name/) 和 [Python 包名归一化](https://packaging.python.org/en/latest/specifications/name-normalization/)。

| 名称 | PyPI | npm | crates.io |
| --- | --- | --- | --- |
| ack | [404](https://pypi.org/pypi/ack/json) | [已存在 0.1.0](https://registry.npmjs.org/ack) | [404](https://crates.io/api/v1/crates/ack) |
| ackctl | [404](https://pypi.org/pypi/ackctl/json) | [404](https://registry.npmjs.org/ackctl) | [404](https://crates.io/api/v1/crates/ackctl) |
| ack-kernel | [404](https://pypi.org/pypi/ack-kernel/json) | [404](https://registry.npmjs.org/ack-kernel) | [404](https://crates.io/api/v1/crates/ack-kernel) |
| agent-coordination-kernel | [404](https://pypi.org/pypi/agent-coordination-kernel/json) | [404](https://registry.npmjs.org/agent-coordination-kernel) | [404](https://crates.io/api/v1/crates/agent-coordination-kernel) |
| orch | [已存在 0.0.2](https://pypi.org/project/orch/) | [已存在 0.1.4](https://registry.npmjs.org/orch) | 未查 |

另查 NuGet 的 [ack](https://api.nuget.org/v3-flatcontainer/ack/index.json) 和 [AgentCoordinationKernel](https://api.nuget.org/v3-flatcontainer/agentcoordinationkernel/index.json) 均为 404。现有源码发行名 orch 与 PyPI 索引同名，未确认发布权限或归属。避免建议用户直接执行 `pip install orch` 或 `uvx orch`。开发者继续按仓库说明从检出的源码使用 uv。若要发布到 PyPI，可优先复查长发行名，单独验证导入名和可执行文件的兼容性。

## 商标初筛

假设目标地区先考虑中国、美国和英国，检索 ACK、ACK Kernel、Agent Coordination Kernel 等文字。优先核对可下载软件和软件服务涉及的第 9、42 类，以及实际业务相关的其他类别。以下是公开索引线索，未取得完整官方在先权利检索结果。

| 地区 | 命中和局限 |
| --- | --- |
| 中国 | [ACK 20066900](https://tm.aliyun.com/detail/33e4_20066900_8) 涉及第 8 类手工具。[ACK VOICE 91999095](https://tm.aliyun.com/detail/829f_91999095_9) 涉及第 9 类音频产品。两条均不能回答开发工具或云软件的可注册性。[中国商标网](https://sbj.cnipa.gov.cn/sbj/sbcx/) 仍需按近似文字、类似群和状态复核 |
| 英国 | [ACK UK00003114137](https://www.trademarkia.com/ack-UK00003114137) 涉及第 9、42 类金融交易软件及服务，值得优先复核。[UK IPO 记录](https://trademarks.ipo.gov.uk/ipo-tmcase/page/Results/1/UK00003114137) 访问遇到验证码，未确认当前有效范围 |
| 美国 | [ACK 99680622](https://trademarks.justia.com/996/80/ack-99680622.html) 公开申请条目涉及第 35、41 类活动与会议。未据此判定软件类别无冲突。[USPTO TSDR](https://tsdr.uspto.gov/#caseNumber=99680622&caseSearchType=US_APPLICATION&caseType=DEFAULT&searchType=statusSearch) 接口需授权，未核实实时案卷 |

[USPTO 混淆判断指南](https://www.uspto.gov/trademarks/search/likelihood-confusion) 说明标志近似与商品服务关联都重要。[WIPO 全球品牌数据库](https://www.wipo.int/en/web/global-brand-database/index) 建议结合国家和地区注册簿。正式投入品牌成本前，应按目标市场核对在审、有效权利、近似拼写、读音、图形和实际商业使用。本次未完成欧盟等其他地区全面检索，未作可注册或不侵权保证。
