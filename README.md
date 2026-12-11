<a id="top"></a>

<div align="center">

<img src="assets/autopilot-logo.svg" alt="Orca Autopilot logo" width="96" height="96" />

<h1>Orca Autopilot</h1>

<p>
  <strong>面向 Orca 的 GitHub Issue 自动驾驶插件与纯终端控制台：一句话提单，Agent 在隔离 worktree 中完成修复、评审、PR 与自动合并，只把需要你决策的事项送到「待处理」队列。</strong><br />
  An Orca plugin and pure-terminal console that turns a plain-language request into an isolated Agent repair loop—implementation, review, PR, and auto-merge—surfacing only the decisions that need you.
</p>

<p>
  <img src="https://img.shields.io/badge/License-MIT-22C55E?style=flat-square" alt="License: MIT" />
  <img src="https://img.shields.io/badge/Orca-1.4.259%2B-2563EB?style=flat-square" alt="Orca 1.4.259+" />
  <img src="https://img.shields.io/badge/Python-3-3776AB?style=flat-square" alt="Python 3" />
  <img src="https://img.shields.io/badge/Node.js-22%2B-339933?style=flat-square" alt="Node.js 22+" />
  <img src="https://img.shields.io/badge/Platforms-macOS%20%7C%20Linux%20%7C%20Windows-64748B?style=flat-square" alt="Platforms: macOS, Linux, Windows" />
  <img src="https://img.shields.io/badge/Bilingual-ZH%20%7C%20EN-0F766E?style=flat-square" alt="Bilingual: Chinese and English" />
</p>

<p>
  <a href="#中文"><strong>中文</strong></a> · <a href="#english"><strong>English</strong></a>
</p>

</div>

---

<a id="中文"></a>
## 中文

### 项目简介

**Orca Autopilot** 把 GitHub Issue 从「提出需求」到「代码合入主干」的全流程接入 Orca 工作区。你可以用一句话提单，也可以在终端控制台中随时介入。

```text
一句话提单 (TUI / Skill)
  → 自动认领带 agent-ready 的 Issue（最多 3 个隔离 worktree 并发）
  → Agent 实现 + 自测 + 独立 Reviewer 复核
  → pre-merge 检查、push、建 PR、轮询 CI、解冲突、squash 合并、同步本地分支
  → 仅将提问、权限审批、冲突熔断或待验收项推送到「待处理」队列与 Orca 状态栏
```

三层组件协同工作：

- **极简 Orca 插件**（`orca-plugin/`）：状态栏实时展示 `Autopilot · N 待处理` 徽标与桌面通知；点击状态栏或按 `Mod+Shift+I` 打开终端控制台。
- **纯终端 TUI 控制台**（`orca-autopilot`）：零外部依赖、无 Webview 开销的全屏 ANSI 界面，支持鼠标点击、滚轮、拖拽文件与剪贴板截图，在任意项目目录即开即用。
- **四个可组合 Skill**：`github-issue-handoff`、`github-issue-repair`、`github-issue-autopilot`、`github-issue-workflow-update` 驱动插件闭环，也可在任意 Agent 会话中单独调用。

### 核心能力

#### 1. 纯终端 TUI 控制台（`orca-autopilot`）

- **对话式输入**：底部固定单行输入框，长文本横向滚动，`Shift+Enter` 换行；支持 `Ctrl+V` 粘贴 macOS / Windows 剪贴板截图与拖入文件，附件以 `[Image #1]` / `[File #1]` 展示，按 `Backspace` 可整块删除。
- **三种提单/开发模式**（按 `Shift+Tab` 或点击轮询「新功能 / 修 Bug / 体验优化」）：
  - `✓ handoff 规范提单`（默认）：经 `github-issue-handoff` 查重并套用模板；
  - `○ direct 快速直提`：点击底部状态栏或执行 `/direct` 切换；
  - `⚡ local 本地直改`：执行 `/local` 在当前分支直接开发，自动 commit、rebase、push，并写入本地直改锁防止与后台自动合并分叉。
- **斜杠命令**：输入 `/` 展开完整命令菜单；`/lite` 切换单会话轻量模式，`/title` 自定义终端标签名，顶部状态徽标可一键暂停/恢复自动处理循环。
- **多语言界面**：内置中文（`zh`）、英文（`en`）与西班牙语（`es`）界面及提示词（`/lang` 或 `ORCA_AUTOPILOT_LANG`）。
- **双视图**：Issues（进行中 / 已完成，含 `/local` 重启恢复与主仓库活跃手动本地会话）与 PRs（打开中 / 历史、CI 与冲突状态）双视图切换。
- **「待处理」介入队列**（仅汇总 Autopilot 托管会话：Issue 修复、Skill 提单、`/local` 本地直改，不含手动普通会话）：
  - 经瞬态防抖确认后的提问/权限审批、纯文字停顿追问、中断或卡死告警、本地直改未收尾停顿；
  - 待验收任务、本地分支分叉冲突与 `gh` 鉴权/Autopilot 停摆告警；
  - 支持一键同意、回复（可附截图/文件）、重试/放弃、重新提单/直改与忽略。

#### 2. 无人值守 Autopilot 闭环

- **隔离并发调度**：通过 Orca 原生 Automation 每 3 分钟无模型预检一次（仅协调器缺失时恢复），一次扫描全部符合策略的 open Issue（含启用前积压），最多 3 个任务在 Orca 子 worktree 中并发执行，不修改你当前的工作树。
- **基线分支识别**：本地分支领先远端或无上游时自动传入 `--base-branch`。
- **依赖图与冲突分组串行**：识别 `Blocked by: #1`、`Depends on: #1`、`前置依赖: #1` 等同仓显式依赖（前置未完成时等待，成环标记 `blocked`），并支持通过 `Conflict Group: <分组>` / `Scope: <分组>` / `冲突分组：<分组>`（逗号分隔多组）或 `conflict-group:<分组>` / `scope:<分组>` 标签声明共享热点作用域；同仓同分组同时最多 1 个活跃 Issue（`claimed`/`running`/`ready-for-review`/`pr-open`），不同分组或未分组任务仍按并发上限并行，并在 `autopilot_admin.py status`（`waiting_on_groups`）与 TUI 队列状态中清晰区分等待原因。
- **超时保护**：运行中持续刷新心跳，超过 45 分钟硬超时或 15 分钟无输出心跳超时即回收 Dispatch 并归档 `.patch`。
- **自动发布与合并**：默认 `publication: "auto-merge"`。Worker 完成实现、自测与独立 Reviewer 复核后，协调器确定性执行 `pre_merge_commands`、push、建 PR、轮询 CI 与合并状态。CI 通过后自动 squash 合并、关闭 Issue、清理 worktree。
- **PR 冲突处理**：PR 出现冲突时先尝试无冲突合并最新基线，必要时在 `policy.max_conflict_resolutions`（默认 2 次）内派发解冲突 Worker 原地更新 PR。
- **本地分支同步与分叉自愈**：`policy.auto_push_local_branch` 在 `auto-merge` 模式下默认开启（干净的本地已提交领先不会阻塞合并），`sync_local_branch`（默认 `true`）会双向同步本地分支：落后时快进拉齐、识别远端 squash merge 已覆盖的等价本地提交或无冲突分叉时自动 rebase 并快进推送、仅本地领先时快进推送；若仍存在真实文件冲突，守护进程在 `policy.max_branch_sync_resolutions`（默认 2 次）上限内自动派发隔离的分支分叉消解 Worker 在本地解冲突并跑通测试，再由宿主机原子更新基线分支并完成 `git fetch` 与非强制 `git push`，超限或推送被拒时停止重试并在账本与 TUI 明确告警。
- **同步安全**：仅在工作区干净且无本地直改锁时快进推送或派发分叉消解，绝不强推。
- **合并暂缓保护**：若本地直改锁活跃、基线分支有未提交改动/进行中的 Git 操作或正在自动消解基线分叉，则暂缓合并并记录原因。
- **轻量模式与发布策略**：`--worker-mode lite` 或 TUI `/lite` 跳过独立 Reviewer 与账本仪式以节省 Token；`pr-only` 只建 PR，`never` 停在 `ready-for-review` 等人工验收。
- **幂等账本**：SQLite schema v6（自动无损迁移旧账本）以不可变 Issue node ID 防止重复派单，记录依赖、冲突分组、所选 Agent、Orca Task/Dispatch/worktree、分支、base/head SHA、PR、合并时间、心跳与失败 `.patch`。
- **重试与熔断**：未完成的 `failed` attempt 默认最多自动重试至总计 2 次，失败则熔断为 `needs-human` 并保留 `.patch`。

#### 3. 四个底层 Agent Skill（可独立使用）

| Skill | 作用 |
| :--- | :--- |
| `github-issue-handoff` | 校验仓库、查重、检查未关闭 Issue 的重叠热点路径并按需补充 `Conflict Group` / `Depends on`，套用 Feature / Bug / Refactor / Research 模板，通过可执行性门禁后创建中文 Issue；安全问题走私密上报渠道。 |
| `github-issue-repair` | 将既有 Issue 归一化为工作包；交互模式先只读分析、获批后修改，用户检查 diff 后才 push / 建 draft PR；仅给仓库 URL 时只读分诊。 |
| `github-issue-autopilot` | 一句话为当前仓库安装/管理本地自动循环，支持 `agent:<id>` 标签覆盖默认 Agent。 |
| `github-issue-workflow-update` | 按需只读检查版本，或从最新稳定 Release 事务式更新四个官方 Skill 并同步已安装的 Autopilot runtime。 |

### 快速开始

#### 环境要求

| 依赖 | 要求 |
| :--- | :--- |
| 操作系统 | macOS、Linux 或 Windows（原生 PowerShell 启动、`.cmd` CLI 包装与剪贴板附件） |
| Orca | **1.4.259+**，且至少配置一个可启动的 Agent（如 Codex、Claude、OMP） |
| GitHub CLI | 已登录认证的 `gh` |
| 运行时 | Python 3；Bun（推荐）或 Node.js >= 22 |

> [!IMPORTANT]
> 请确保 `~/.local/bin` 在 `PATH` 中。从旧版本升级时，如残留 `github-issue-creator/` 目录，请手动删除，避免与 `github-issue-handoff/` 冲突；安装完成后建议重启 Agent 会话以加载最新 Skill。

#### 安装（插件 + 终端命令 + 全部内置 Skill）

**方式一：通过 Orca 原生命令安装（最推荐）**

无需克隆仓库，执行一条命令并按提示授权：

```sh
orca plugin install Niall-Young/orca-autopilot
```

插件首次激活会自动把 4 个内置 Skill 同步到本机已检测到的 Agent 运行时（`~/.claude/skills`、`~/.codex/skills`、`~/.agents/skills`、`~/.gemini/antigravity-cli/skills`），并在 `~/.local/bin` 创建 `orca-autopilot` 终端命令。

**方式二：从 Release 完整包或源码离线安装**

从 [GitHub Releases](https://github.com/Niall-Young/orca-autopilot/releases/latest) 下载 `github-issue-workflow-full-vX.Y.Z.tar.gz`（或 `git clone` 仓库），在目录内执行：

```sh
./scripts/orca-autopilot --install
```

安装器会把运行文件独立复制到 `~/.local/share/orca-autopilot/`、链接 `~/.local/bin/orca-autopilot`（含兼容别名 `orca-board`）、安装全部 4 个内置 Skill，并调用 `orca plugin install` 正式安装插件。

> [!NOTE]
> 安装完成后可安全删除源码或解压目录。常用安装参数：

| 参数 | 说明 |
| :--- | :--- |
| `--dev` | 开发调试：链接当前源码目录并以 `orca plugin dev load` 加载插件。 |
| `--no-plugin` / `--no-skills` | 按需跳过 Orca 插件或内置 Skill 安装。 |
| `--install-dir` / `--bin-dir` / `--skills-dir` | 自定义运行文件、命令与 Skill 的安装路径。 |

#### 运行

- 在 Orca 底部状态栏点击 **Autopilot**，或按 `Mod+Shift+I`（macOS 为 `Cmd`，Windows/Linux 为 `Ctrl`）；
- 或在**任意项目目录的终端**直接运行：

```sh
orca-autopilot
```

#### 更新

```sh
orca-autopilot update
```

该命令（等价于 `orca-autopilot --update`）会从最新稳定 Release 下载并校验 SHA-256，一站式更新运行文件、CLI、全部 4 个内置 Skill、Orca 插件与已安装仓库的 Autopilot runtime。更多方式见[更新机制](#更新机制)。

### 使用方法

#### 1. 终端控制台日常操作

打开 `orca-autopilot`，在底部输入框输入需求并回车即可提单。常用快捷键与斜杠命令：

| 操作 / 命令 | 说明 |
| :--- | :--- |
| `Enter` / `Shift+Enter` | 提交需求 / 换行 |
| `Shift+Tab` | 轮询切换 Issue 类型（新功能 / 修 Bug / 体验优化） |
| `Ctrl+V` 或拖入文件 | 粘贴 macOS / Windows 剪贴板截图或附加文件（生成 `[Image #1]` / `[File #1]`） |
| `/bug` `/feature` `/polish` | 切换类型或直接附带描述提单 |
| `/handoff` `/direct` `/local` | 切换「Skill 规范提单」「快速直提」与「本地直改（自动防分叉）」 |
| `/lite` | 切换后台单会话轻量模式省 Token（`/lite on\|off`） |
| `/agent` | 分别配置工作树默认执行 Agent、`agent:<id>` 允许列表与 Handoff 写 Issue Agent |
| `/autopilot` `/stop` | 开启或暂停当前仓库的自动处理循环 |
| `/title` | 自定义终端标签名称（`/title 新名称`，留空恢复默认 `Autopilot`；也支持启动参数 `--title`） |
| `/lang` | 切换控制台界面与提示词语言（`/lang zh\|en\|es`，也支持环境变量 `ORCA_AUTOPILOT_LANG`） |
| `/paste` `/clear` | 粘贴剪贴板附件 / 清空当前输入、附件与追提关联 |
| `/issues` `/prs` `/refresh` `/quit` | 切换视图、手动刷新、退出控制台 |

更多 TUI 交互细节见 [`orca-plugin/README.md`](orca-plugin/README.md)。

#### 2. 管理仓库的 Autopilot 循环

可在控制台执行 `/autopilot`，或在项目会话中对 Agent 说「构建 Issue 循环检查机制」，也可直接用命令行管理：

```sh
# 为仓库安装自动循环（支持 --handoff-agent、--publication auto-merge|pr-only|never 等参数）
python3 github-issue-autopilot/scripts/autopilot_admin.py install --repo-path /absolute/repository/root --agent codex --handoff-agent claude

# 查看已安装仓库与只读健康检查
python3 github-issue-autopilot/scripts/autopilot_admin.py list
python3 github-issue-autopilot/scripts/autopilot_admin.py doctor --repo-path /absolute/repository/root

# 清理超过 24 小时的历史失败/废弃 worktree（保留 .patch 归档）
python3 github-issue-autopilot/scripts/autopilot_admin.py prune --repo-path /absolute/repository/root --older-than-hours 24
```

移除 Orca 项目或删除本地仓库前，建议先结算未决任务再卸载：

```sh
python3 github-issue-autopilot/scripts/autopilot_admin.py stop --repository owner/repo
python3 github-issue-autopilot/scripts/autopilot_admin.py discard --repo-path /absolute/repository/root --issue-url URL
python3 github-issue-autopilot/scripts/autopilot_admin.py uninstall --repository-id REPOSITORY_ID
```

`uninstall` 会拒绝未决任务，导出 Automation 历史，并将配置、SQLite 账本、日志与 runtime 副本归档到 `~/.local/state/github-issue-autopilot/archives/`，不会删除本地仓库。完整配置项见 [`github-issue-autopilot/references/configuration.md`](github-issue-autopilot/references/configuration.md)。

#### 3. 单独调用底层 Skill

```sh
$github-issue-handoff https://github.com/owner/repo 帮我排查登录接口偶发超时的问题
$github-issue-repair https://github.com/owner/repo/issues/123
$github-issue-repair https://github.com/owner/repo
```

### 常用配置

配置由 `autopilot_admin.py install` 写入，安装后可按需调整。下表为最常用的策略项，完整字段与说明见 [`configuration.md`](github-issue-autopilot/references/configuration.md)。

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `max_concurrent_workers` | `3` | 并发 worker 上限（1–3）。 |
| `max_attempts` | `2` | 同一 Issue 的自动尝试总次数（含首次）。 |
| `worker_timeout_seconds` | `2700`（45 分钟） | 单次 worker 硬超时。 |
| `heartbeat_timeout_seconds` | `900`（15 分钟） | 无输出心跳超时；`0` 关闭停顿检测。 |
| `policy.publication` | `auto-merge` | `auto-merge` / `pr-only` / `never`。 |
| `policy.worker_mode` | `standard` | `standard` 含独立 Reviewer；`lite` 单会话省 Token。 |
| `policy.sync_local_branch` | `true` | 合并后零 Token 同步本地基线分支。 |
| `policy.auto_push_local_branch` | `auto-merge` 下 `true` | 本地干净领先时快进推送，绝不强推。 |
| `policy.max_conflict_resolutions` | `2` | 自动解冲突次数上限；`0` 关闭。 |
| `policy.merge_method` | `squash` | `squash` / `merge` / `rebase`。 |

### 更新机制

更新不会在后台自动运行。推荐用一行命令完成全量更新：

```sh
orca-autopilot update
```

| 方式 | 命令 | 说明 |
| :--- | :--- | :--- |
| 一键全量更新（推荐） | `orca-autopilot update` | 从最新稳定 Release 下载并校验 SHA-256，更新运行文件、CLI、4 个 Skill、Orca 插件与已安装仓库的 Autopilot runtime。 |
| 从本地源码同步 | `orca-autopilot update --from /path/to/repo` | 开发调试时直接同步本地源码。 |
| Agent 会话内检查/更新 | `$github-issue-workflow-update ...` | 只读检查版本，或事务式更新四个官方 Skill 与已安装 runtime。 |
| 仅升级插件 | `orca plugin update` | 通过 `orca plugin install` 安装插件时使用。 |

`github-issue-workflow-update` 的两种用法：

- **检查**为只读操作，仅比较当前版本与最新稳定 Release；
- **更新**会校验来源、SHA-256、清单与逐文件哈希后事务式替换四个官方 Skill 并同步已安装的 Autopilot runtime，失败自动回滚（保留配置、SQLite 账本、日志、attempt 历史和 worktree）。

```sh
$github-issue-workflow-update 检查 issue-workflow 更新
$github-issue-workflow-update 更新 issue-workflow
```

### 项目结构

```text
.
├── orca-plugin.json               # Orca 插件清单（id: issue-autopilot，支持 orca plugin install）
├── orca-plugin/                   # Orca Autopilot 纯终端 TUI 控制台与状态栏插件源码
│   ├── README.md                  # 插件与 TUI 交互详细说明
│   └── src/                       # 终端 TUI 引擎（src/tui/）、状态栏 worker、数据桥接与测试
├── scripts/
│   ├── orca-autopilot             # 一键安装并启动 Orca Autopilot 终端控制台的 CLI
│   └── build_release.py           # 构建带清单与校验和的可复现发布包
├── github-issue-handoff/          # 规范提单与交接 Skill
├── github-issue-repair/           # Issue 分诊与受控修复 Skill（含 run_state.py 账本）
├── github-issue-autopilot/        # 自动发现、依赖调度、并发修复与 PR 自动合并引擎
├── github-issue-workflow-update/  # 稳定 Release 检查与事务式更新 Skill
├── tests/                         # CLI、修复账本、自动调度与更新器单元测试
├── .github/workflows/release.yml  # Tag 触发测试、构建并发布稳定包
├── AGENTS.md                      # Agent 协作与提交规范
├── assets/autopilot-logo.svg      # 项目 Logo
├── ROADMAP.md                     # 分阶段演进路线图
└── LICENSE                        # MIT 许可证
```

### 开发与验证

| 检查 | 命令 |
| :--- | :--- |
| Python 单元测试（CLI、账本、调度器、更新器） | `python3 -m unittest discover -s tests -v` |
| Orca 插件与 TUI 测试 | `bun test ./orca-plugin/src` |
| Orca 插件校验 | `orca plugin validate . --json` |
| Orca 插件测试 | `orca plugin test . --json` |
| Orca 插件检查 | `orca plugin check . --json` |
| 本地构建发布包 | `python3 scripts/build_release.py --tag "v$(cat github-issue-workflow-update/VERSION)" --commit "$(git rev-parse HEAD)" --output /tmp/issue-workflow-dist` |

真实 GitHub 提单与回读需通过 `gh repo view`、`gh issue create`、`gh issue view` 进行端到端验证。

### 成熟度与安全边界

当前已完成单机 Orca 状态栏插件、零依赖终端控制台、SQLite 幂等账本、隔离 worktree 并发调度、自动建 PR / 解冲突 / 自动合并、本地分支同步以及稳定 Release 事务式更新；多机分布式调度尚未启用。

> [!WARNING]
> 普通用户进程属于「降低风险的隔离」，不是保护全部本地机密的强安全沙箱。处理不可信仓库时请使用低权限账户或更强隔离环境。

详见 [ROADMAP.md](ROADMAP.md#中文)。

### 许可证

本项目使用 [MIT License](LICENSE)。

<p align="right"><a href="#english">English</a> · <a href="#top">返回顶部 ↑</a></p>

---

<a id="english"></a>
## English

### Overview

**Orca Autopilot** brings the full GitHub Issue lifecycle—from plain-language request to merged code—into Orca workspaces. You can file a request in one sentence and step in from the terminal console whenever you want.

```text
Plain-language request (TUI / Skill)
  → Claim eligible agent-ready Issues (up to 3 concurrent isolated worktrees)
  → Agent implementation + self-testing + independent Reviewer verification
  → Pre-merge checks, push, PR creation, CI polling, conflict resolution, squash merge & local branch sync
  → Surface only questions, permission prompts, conflict circuit-breaks, or review-ready items in Needs You & the Orca status bar
```

Three coordinated layers:

- **Minimal Orca Plugin** (`orca-plugin/`): renders a live `Autopilot · N 待处理` status-bar badge and desktop notifications; click the badge or press `Mod+Shift+I` to open the terminal console.
- **Pure-Terminal TUI Console** (`orca-autopilot`): a zero-dependency full-screen ANSI interface with zero webview overhead, supporting mouse click, scroll, file drag-and-drop, and clipboard screenshot paste in any project terminal.
- **Four Composable Skills**: `github-issue-handoff`, `github-issue-repair`, `github-issue-autopilot`, and `github-issue-workflow-update` power the automated loop and can also be invoked directly in any Agent session.

### Features

#### 1. Pure-Terminal TUI Console (`orca-autopilot`)

- **Chat-style input**: a fixed single-row composer with horizontal scrolling and `Shift+Enter` newlines; supports `Ctrl+V` clipboard screenshot paste on macOS / Windows and dragged files, shown as inline `[Image #1]` / `[File #1]` tokens that `Backspace` deletes atomically.
- **Three submission/dev modes** (press `Shift+Tab` or click to cycle Feature / Bug / Polish):
  - `✓ handoff 规范提单` (default): deduplication and template enforcement via `github-issue-handoff`.
  - `○ direct 快速直提`: click the footer toggle or run `/direct`.
  - `⚡ local 本地直改`: run `/local` to develop directly on the current branch with automatic commit, rebase, and push plus a local-dev lock that prevents divergence from the background auto-merge loop.
- **Slash commands**: type `/` for the full command menu; `/lite` toggles single-session lite mode, `/title` customizes the terminal tab name, and header badges pause or resume the autopilot loop with one click.
- **Multi-language UI**: built-in Chinese (`zh`), English (`en`), and Spanish (`es`) UI and prompt localization (`/lang` or `ORCA_AUTOPILOT_LANG`).
- **Dual views**: switch between Issues (In Progress / Completed, including `/local` restart recovery and active manual local Agent sessions in the primary repo) and Pull Requests (Open / history with CI and conflict indicators).
- **Needs You queue** (Autopilot-managed sessions only—Issue repair workers, Skill handoffs, and `/local` direct-dev sessions, excluding manual user sessions):
  - Debounced questions and permission prompts, plain-text pauses, stalled or interrupted alerts, and unfinished-lock pauses.
  - Review-ready tasks, diverged/conflicting local-branch alerts, and `gh` auth or stalled-Autopilot health alerts.
  - One-click approve, reply (with attachments), retry/discard, resubmit/retry-local, and dismiss.

#### 2. Unattended Autopilot Loop

- **Isolated concurrent dispatch**: a native Orca Automation prechecks every 3 minutes with zero model turns when healthy, records all eligible open Issues (including backlog created before activation), and runs up to 3 tasks concurrently in Orca child worktrees without touching your active checkout.
- **Base branch detection**: passes `--base-branch` automatically when the local branch is ahead of upstream or untracked.
- **Dependency graph & conflict-group serialization**: parses same-repo prerequisites (`Blocked by: #1`, `Depends on: #1`, `前置依赖: #1`), waits until dependencies are locally `merged`/`accepted` or `CLOSED` on GitHub, and flags cycles as `blocked`; also parses conflict-group / scope declarations (`Conflict Group: <group>`, `Scope: <group>`, `冲突分组：<group>`, comma-separated, or `conflict-group:<group>` / `scope:<group>` labels) so at most one Issue per group is active (`claimed`/`running`/`ready-for-review`/`pr-open`) in the same repository while unrelated groups and ungrouped Issues run in parallel, with distinct waiting reasons surfaced in `autopilot_admin.py status` (`waiting_on_groups`) and the TUI queue.
- **Timeout recovery**: refreshes worker heartbeats continuously and stops/releases timed-out workers (default 45m hard timeout, 15m heartbeat timeout) while archiving diffs to `.patch`.
- **Automated publication & merge**: defaults to `publication: "auto-merge"`. After implementation, self-testing, and independent review, the coordinator deterministically runs `pre_merge_commands`, pushes the branch, opens a PR, and monitors CI and mergeability. Once CI passes, it squash-merges, closes the Issue, and cleans up the worktree.
- **PR conflict handling**: on PR conflicts, it first attempts a clean merge of the latest base branch, then queues a bounded conflict-resolution worker up to `policy.max_conflict_resolutions` (default `2`) that updates the existing PR branch in place.
- **Bidirectional branch sync & divergence recovery**: with `policy.auto_push_local_branch` enabled by default in `auto-merge` mode (clean committed local commits ahead of `origin` do not block auto-merge), `sync_local_branch` (default `true`) performs zero-AI sync—fast-forwarding when behind, deterministically skipping squash-subsumed local commits or auto-rebasing and fast-forward pushing conflict-free diverged commits, and fast-forward pushing clean ahead local commits. When file conflicts remain, the daemon dispatches an isolated branch-divergence resolution worker up to `policy.max_branch_sync_resolutions` (default `2`) to resolve conflicts and run tests locally without sandbox GitHub network access, after which the host atomically updates the base branch and completes `git fetch` + non-force `git push`, stopping visibly in the ledger and TUI if retries are exhausted or push is rejected.
- **Sync safety**: sync only fast-forward pushes or dispatches divergence resolution when the worktree is clean and no local direct-dev lock is active, and never force-pushes.
- **Merge deferral guard**: merging is deferred with the reason recorded when a local direct-dev lock is active, a local base-branch divergence resolution is running, or the base branch has uncommitted changes or an in-progress Git operation.
- **Lite mode & publication policies**: `--worker-mode lite` or TUI `/lite` skips the separate Reviewer and ledger ceremony to save tokens; `pr-only` stops after opening a PR, and `never` stops at `ready-for-review` for manual acceptance.
- **Idempotent ledger**: SQLite schema v6 (migrating older ledgers losslessly) deduplicates immutable Issue node IDs and tracks dependencies, conflict groups, selected Agents, Orca Task/Dispatch/worktree IDs, branches, base/head SHAs, PRs, merge timestamps, heartbeats, and failure `.patch` archives.
- **Retries & circuit-breaks**: unfinished `failed` attempts retry automatically up to 2 total attempts by default, then circuit-break to `needs-human` with the `.patch` preserved.

#### 3. Four Composable Agent Skills

| Skill | Purpose |
| :--- | :--- |
| `github-issue-handoff` | Validates repositories, detects duplicates, aligns `Conflict Group` / `Depends on` against open Issues touching overlapping hotspot files, applies Feature / Bug / Refactor / Research templates, and creates a Chinese Issue only after its executability gate passes; routes security reports privately. |
| `github-issue-repair` | Normalizes Issues into work packages; interactive mode requires scope approval before local edits and explicit authorization before push/draft PR; repository URLs default to read-only triage. |
| `github-issue-autopilot` | Installs and manages the per-repository local loop, supporting per-Issue `agent:<id>` label overrides. |
| `github-issue-workflow-update` | Checks versions read-only or transactionally updates all four official Skills and installed Autopilot runtimes from the latest stable Release. |

### Quick Start

#### Prerequisites

| Dependency | Requirement |
| :--- | :--- |
| Operating system | macOS, Linux, or Windows (native PowerShell launch, `.cmd` CLI shims, and clipboard attachment support). |
| Orca | **1.4.259+**, with at least one Agent Orca can launch (such as Codex, Claude, or OMP). |
| GitHub CLI | An authenticated `gh`. |
| Runtime | Python 3; Bun (recommended) or Node.js >= 22. |

> [!IMPORTANT]
> Ensure `~/.local/bin` is in `PATH`. When upgrading from older versions, remove any legacy `github-issue-creator/` directory to avoid conflicts with `github-issue-handoff/`; restart Agent sessions after installation to pick up updated Skills.

#### Install (Plugin + CLI + All Bundled Skills)

**Option 1: Native Orca plugin install (recommended)**

No git clone required—install directly from GitHub and approve once:

```sh
orca plugin install Niall-Young/orca-autopilot
```

On first activation, the plugin automatically syncs all four bundled Skills into every detected local Agent skill directory (`~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`, `~/.gemini/antigravity-cli/skills`) and links `orca-autopilot` into `~/.local/bin`.

**Option 2: Offline install from a Release bundle or source checkout**

Download `github-issue-workflow-full-vX.Y.Z.tar.gz` from [GitHub Releases](https://github.com/Niall-Young/orca-autopilot/releases/latest) (or `git clone` the repo) and run:

```sh
./scripts/orca-autopilot --install
```

The installer copies runtime files standalone to `~/.local/share/orca-autopilot/`, links `~/.local/bin/orca-autopilot` (plus legacy alias `orca-board`), installs all four bundled Skills, and runs `orca plugin install`.

> [!NOTE]
> You can safely delete the cloned or extracted directory afterward. Common install flags:

| Flag | Description |
| :--- | :--- |
| `--dev` | Development mode: link directly to the source checkout and load the plugin via `orca plugin dev load`. |
| `--no-plugin` / `--no-skills` | Skip Orca plugin or bundled Skill installation. |
| `--install-dir` / `--bin-dir` / `--skills-dir` | Customize runtime, CLI, and Skill target directories. |

#### Run

- Click **Autopilot** in Orca's status bar, or press `Mod+Shift+I` (`Cmd` on macOS, `Ctrl` on Windows/Linux);
- Or run in **any project terminal**:

```sh
orca-autopilot
```

#### Update

```sh
orca-autopilot update
```

This command (alias for `orca-autopilot --update`) downloads and SHA-256-verifies the latest stable Release, updating runtime files, the CLI, all four bundled Skills, the Orca plugin, and installed repository Autopilot runtimes in one shot. See [Update Mechanism](#update-mechanism) for other options.

### Usage

#### 1. Daily Workflow in the Terminal Console

Launch `orca-autopilot`, type your request in the bottom composer, and press `Enter`:

| Action / Command | Description |
| :--- | :--- |
| `Enter` / `Shift+Enter` | Submit request / insert newline |
| `Shift+Tab` | Cycle Issue kind (Feature / Bug / Polish) |
| `Ctrl+V` or drag files | Paste macOS / Windows clipboard screenshot or attach files as `[Image #1]` / `[File #1]` |
| `/bug` `/feature` `/polish` | Switch kind or submit directly with description |
| `/handoff` `/direct` `/local` | Switch structured Skill handoff, fast direct Issue, or local direct-on-branch dev |
| `/lite` | Toggle single-session lite worker mode to save tokens (`/lite on\|off`) |
| `/agent` | Configure the Worktree default execution Agent, `agent:<id>` allowed list, and Handoff Issue-drafting Agent separately |
| `/autopilot` `/stop` | Start or pause the repository's autopilot loop |
| `/title` | Customize the terminal tab title (`/title New Name`, empty to restore `Autopilot`; also supports `--title` on launch) |
| `/lang` | Switch console UI and prompt language (`/lang zh\|en\|es`, or set `ORCA_AUTOPILOT_LANG`) |
| `/paste` `/clear` | Paste a clipboard attachment / clear the current draft, attachments, and follow-up link |
| `/issues` `/prs` `/refresh` `/quit` | Switch views, refresh data, or exit the console |

See [`orca-plugin/README.md`](orca-plugin/README.md) for full TUI interaction details.

#### 2. Manage Repository Autopilot Loops

Run `/autopilot` inside the console, ask your Agent to "build an Issue loop," or manage loops via CLI:

```sh
# Install a repository loop (supports --handoff-agent, --publication auto-merge|pr-only|never, etc.)
python3 github-issue-autopilot/scripts/autopilot_admin.py install --repo-path /absolute/repository/root --agent codex --handoff-agent claude

# List installed repositories and run read-only diagnostics
python3 github-issue-autopilot/scripts/autopilot_admin.py list
python3 github-issue-autopilot/scripts/autopilot_admin.py doctor --repo-path /absolute/repository/root

# Prune stale failed/discarded worktrees older than 24 hours (preserving .patch archives)
python3 github-issue-autopilot/scripts/autopilot_admin.py prune --repo-path /absolute/repository/root --older-than-hours 24
```

Before removing an Orca project or deleting a local checkout, settle pending work and uninstall cleanly:

```sh
python3 github-issue-autopilot/scripts/autopilot_admin.py stop --repository owner/repo
python3 github-issue-autopilot/scripts/autopilot_admin.py discard --repo-path /absolute/repository/root --issue-url URL
python3 github-issue-autopilot/scripts/autopilot_admin.py uninstall --repository-id REPOSITORY_ID
```

`uninstall` refuses unresolved work, exports Automation history, and archives config, SQLite ledgers, logs, and runtime copies under `~/.local/state/github-issue-autopilot/archives/` without deleting your repository. See [`github-issue-autopilot/references/configuration.md`](github-issue-autopilot/references/configuration.md) for all policy options.

#### 3. Invoke Individual Skills

```sh
$github-issue-handoff https://github.com/owner/repo Investigate occasional login API timeouts
$github-issue-repair https://github.com/owner/repo/issues/123
$github-issue-repair https://github.com/owner/repo
```

### Common Configuration

Configuration is written by `autopilot_admin.py install` and can be adjusted afterward. The table below covers the most common policy fields; see [`configuration.md`](github-issue-autopilot/references/configuration.md) for the full reference.

| Option | Default | Description |
| :--- | :--- | :--- |
| `max_concurrent_workers` | `3` | Maximum concurrent workers (1–3). |
| `max_attempts` | `2` | Total automatic attempts per Issue, including the first. |
| `worker_timeout_seconds` | `2700` (45m) | Hard timeout for a single worker. |
| `heartbeat_timeout_seconds` | `900` (15m) | No-output heartbeat timeout; `0` disables stall detection. |
| `policy.publication` | `auto-merge` | `auto-merge` / `pr-only` / `never`. |
| `policy.worker_mode` | `standard` | `standard` includes an independent Reviewer; `lite` runs a single session to save tokens. |
| `policy.sync_local_branch` | `true` | Sync the local base branch with zero AI tokens after merging. |
| `policy.auto_push_local_branch` | `true` under `auto-merge` | Fast-forward push clean local commits ahead; never force-push. |
| `policy.max_conflict_resolutions` | `2` | Maximum automatic conflict-resolution rounds; `0` disables. |
| `policy.merge_method` | `squash` | `squash` / `merge` / `rebase`. |

### Update Mechanism

Updates never run automatically in the background. The recommended path is a single command for a full upgrade:

```sh
orca-autopilot update
```

| Method | Command | Description |
| :--- | :--- | :--- |
| One-command full update (recommended) | `orca-autopilot update` | Downloads and SHA-256-verifies the latest stable Release, updating runtime files, the CLI, all four Skills, the Orca plugin, and installed repository Autopilot runtimes. |
| Sync from a local checkout | `orca-autopilot update --from /path/to/repo` | Sync directly from local source for development. |
| Check or update inside an Agent session | `$github-issue-workflow-update ...` | Run a read-only version check, or transactionally update the four official Skills and installed runtimes. |
| Upgrade the plugin only | `orca plugin update` | For plugins installed via `orca plugin install`. |

The `github-issue-workflow-update` Skill has two modes:

- **Check** is read-only and reports installed vs. latest stable Release versions.
- **Update** verifies origin, SHA-256, manifest, and per-file hashes, transactionally replaces the four official Skills, and refreshes installed Autopilot runtimes with automatic rollback on failure (preserving configs, SQLite ledgers, logs, attempt history, and worktrees).

```sh
$github-issue-workflow-update check for issue-workflow updates
$github-issue-workflow-update update issue-workflow
```

### Project Structure

```text
.
├── orca-plugin.json               # Orca plugin manifest (id: issue-autopilot, supports orca plugin install)
├── orca-plugin/                   # Orca Autopilot pure-terminal TUI + status-bar plugin source
│   ├── README.md                  # Plugin & TUI interaction guide
│   └── src/                       # Terminal TUI engine (src/tui/), worker, data bridge, tests
├── scripts/
│   ├── orca-autopilot             # One-command CLI installer and TUI launcher
│   └── build_release.py           # Deterministic release bundle builder with checksums
├── github-issue-handoff/          # Structured Issue creation & handoff Skill
├── github-issue-repair/           # Issue triage & controlled repair Skill (with run_state.py)
├── github-issue-autopilot/        # Auto-discovery, dependency scheduling & PR auto-merge engine
├── github-issue-workflow-update/  # Stable Release checker & transactional updater Skill
├── tests/                         # Unit tests for CLI, ledgers, scheduler, and updater
├── .github/workflows/release.yml  # Tag-triggered testing and stable Release publishing
├── AGENTS.md                      # Agent collaboration and commit rules
├── assets/autopilot-logo.svg      # Project logo
├── ROADMAP.md                     # Phased evolution roadmap
└── LICENSE                        # MIT license
```

### Development and Verification

| Check | Command |
| :--- | :--- |
| Python unit tests (CLI, ledger, scheduler, updater) | `python3 -m unittest discover -s tests -v` |
| Orca plugin and TUI tests | `bun test ./orca-plugin/src` |
| Orca plugin validation | `orca plugin validate . --json` |
| Orca plugin tests | `orca plugin test . --json` |
| Orca plugin checks | `orca plugin check . --json` |
| Local release bundle build | `python3 scripts/build_release.py --tag "v$(cat github-issue-workflow-update/VERSION)" --commit "$(git rev-parse HEAD)" --output /tmp/issue-workflow-dist` |

End-to-end GitHub mutations are verified via `gh repo view`, `gh issue create`, and `gh issue view`.

### Maturity and Security Boundary

Single-machine Orca status-bar integration, the zero-dependency terminal TUI, SQLite idempotent claims, isolated child-worktree concurrency, automated PR creation/conflict resolution/auto-merge, local branch sync, and stable-Release transactional updates are implemented; multi-machine scheduling is not enabled.

> [!WARNING]
> A normal user process provides reduced-risk isolation rather than a hard security sandbox protecting all local secrets. Use a low-privilege account or stronger sandbox for untrusted repositories.

See [ROADMAP.md](ROADMAP.md#english) for details.

### License

This project is licensed under the [MIT License](LICENSE).

<p align="right"><a href="#中文">中文</a> · <a href="#top">Back to top ↑</a></p>
