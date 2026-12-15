# Agent-LongRun-Framework v4

[English](README.md) | 简体中文

把「Agent 执行状态机」和「MCP 记忆路由」耦合成一条可中断、可恢复、可审计的长任务流水线。

任务开始先查记忆 → 执行受状态机与单轮写租约约束 → 中断/阶段完成时先提交 state
（唯一提交点）、再写 journal 与归档记忆、最后输出断点。

> **配套记忆路由器：** [`agent-memory-router-v2`](https://github.com/lss486558354-ship-it/agent-memory-router-v2)
> —— 每个项目独立的 SQLite 记忆库 + 原文目录，本框架默认用它作为记忆后端。

> 不是又一个 Agent 框架。没有 LLM 调用、没有编排 DSL，只有一层很薄的胶水：
> 让「执行」和「记忆」互为前提。
>
> v3 起，写权限是**单轮租约**：一次 `enable_writes()` 只对当前对话轮次有效，
> `begin_turn()` / `end_turn()` / `checkpoint()` / `resume()` 都会收回，
> 防止一次放行后持续执行。
>
> **核心设计理念：Agent 的运作，就像跟产品经理对接。**
> **对话态（只读）**：与 Agent 对齐颗粒度——澄清需求、探讨方案；
> **执行态（可写）**：审核通过方案后的任务下发——闭门写代码，绝不瞎发散。
>
> 7 态状态机负责「现在该谈还是该做」，单轮写租约负责「这一轮准不准动手」，
> 物理隔离对话与执行，杜绝 AI 越权瞎改。
>
> v2 起，状态与记忆都绑定到**当前项目根目录**：`<项目>/.longrun/` + `<项目>/memory.db`，
> 不同项目互不串味。
>
> v4 起，断点采用明确的提交协议：**state CAS 是唯一提交点**，
> 之后才写 journal 与记忆归档；CAS 失败方不会留下 orphan 断点，
> 归档失败则不输出断点。恢复顺序固定为 `state → journal → memory`。

![agent-longrun demo](docs/demo.gif?v=4.1)

*`agent-longrun demo`：只读 → 授权 → 断点（state CAS → journal → 归档）→ 恢复 → 租约失效 → 重新授权。*

## 解决什么问题

| 只有状态机 | 只有记忆 | 两者耦合（本框架） |
|------------|----------|--------------------|
| 断点存在本地，换机器就丢 | 记忆里有进度，但没人约束何时读写 | 本地热状态 + 记忆冷备份，互为恢复路径 |
| 可以随意跳状态 | 可以随意覆盖进度 | 非法流转失败，未完成任务不可覆盖 |
| 不记录为什么这么做 | 只记结果，不记执行边界 | 决策、阶段、门禁状态一起归档 |

## 架构

```mermaid
flowchart LR
    U[用户任务] --> A["LongRunAgent(root=项目根)<br/>start_task"]

    A -->|铁律一<br/>search_memory| M[("本项目 memory.db<br/>raw_data/")]
    M -->|摘要 + 按需原文| A

    A --> S[状态机<br/>in_progress / read_only]
    S -->|调研完成<br/>enable_writes| W[状态机<br/>writable]
    W --> X[执行阶段]

    X --> C{中断 / 阶段完成?}
    C -->|否| X
    C -->|是| P[checkpoint<br/>生成断点 + 机器标记]

    P -->|唯一提交点<br/>archive_pending=true| L[("<项目根>/.longrun/<br/>state.json")]
    P -->|提交后凭证| J[".longrun/<br/>checkpoint_journal.json"]
    P -->|铁律二<br/>save_memory| M
    M -->|成功| O[清 pending<br/>输出断点文本]
    M -->|失败| F[保持 pending<br/>CheckpointArchiveError<br/>不输出断点]

    O --> R[resume / retry_pending_checkpoint]
    F --> R
    J --> R
    R -->|state → journal → memory| S

    R -.本地状态丢失时.-> M
```

`LongRunAgent(root=...)` 同时决定两件事：

- 热状态写到 `<root>/.longrun/`（state + 单槽 journal）
- 默认 `MCPMemoryBackend` 以 `--project_path <root>` 启动，记忆写到 `<root>/memory.db`

因此 `resume()` 读到的状态和记忆永远属于同一个项目。

### 执行状态机

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> in_progress: start_task
    in_progress --> paused: checkpoint(interrupt)
    in_progress --> blocked: note_blocked
    in_progress --> waiting_verification: checkpoint(status=waiting_verification)
    in_progress --> completed: finish / checkpoint(complete)
    in_progress --> failed: 失败
    paused --> in_progress: resume
    blocked --> in_progress: resume / 阻塞解除
    waiting_verification --> in_progress: 退回修改
    waiting_verification --> completed: 验收通过
    completed --> [*]
    failed --> [*]
```

### 一次断点的时序

```mermaid
sequenceDiagram
    autonumber
    participant Agent
    participant LRA as LongRunAgent
    participant State as 状态机
    participant Mem as MCP Memory

    Agent->>LRA: start_task(desc)
    LRA->>Mem: search_memory(关键词)
    Mem-->>LRA: 本项目摘要列表
    LRA->>Mem: read_raw_data(top 1)
    LRA->>State: pending → in_progress（read_only）
    LRA-->>Agent: 摘要 + 历史上下文

    Agent->>LRA: enable_writes("方案已确认")
    LRA->>State: read_only → writable

    Agent->>LRA: checkpoint(reason, next_step, decisions)
    LRA->>LRA: 收回租约 + 渲染断点 + <!-- longrun-state -->
    LRA->>State: in_progress → paused（archive_pending=true）← 提交点
    LRA->>LRA: 写 .longrun/checkpoint_journal.json
    LRA->>Mem: save_memory(type=session)
    alt 归档成功
        Mem-->>LRA: S_xxxx
        LRA->>State: archive_pending=false + checkpoint_id
        LRA->>LRA: 删除 journal
        LRA-->>Agent: 断点文本
    else 归档失败
        LRA-->>Agent: CheckpointArchiveError（保持 pending，不输出断点）
    end
```

CAS 失败时不会走到 `save_memory`，所以失败方不会留下 orphan 断点。
恢复时由 `resume()` / `retry_pending_checkpoint()` 按
`archive → journal → 按 state 降级重渲染` 的顺序补档。

## 快速开始

### 一条命令（从 Git 安装）

```bash
python -m pip install "agent-memory-router @ git+https://github.com/lss486558354-ship-it/agent-memory-router-v2.git"
python -m pip install "agent-longrun-framework @ git+https://github.com/lss486558354-ship-it/Agent-LongRun-Framework-v3.git"

agent-longrun demo
```

`agent-longrun demo` 会在临时目录跑完整链路：

```text
start_task（只读）
  → enable_writes（只解锁当前轮）
  → checkpoint（state CAS → journal → 归档 → 输出）
  → 新 Agent resume（回到只读）
  → 重新 enable_writes
  → finish
```

如果 `agent-longrun` 不在 PATH，先激活安装它的虚拟环境；
`agent-projects` 不在 PATH 时，用 `python -m projects_cli init`。

### 仓库开发

```bash
git clone https://github.com/lss486558354-ship-it/agent-memory-router-v2.git
git clone https://github.com/lss486558354-ship-it/Agent-LongRun-Framework-v3.git

cd Agent-LongRun-Framework-v3
python -m pip install -e ".[dev]"
python -m pip install -e ../agent-memory-router-v2

python -m pytest tests/ -q                    # 107 passed（已安装 router）
python examples/01_interrupted_task.py        # 本地后端
python examples/01_interrupted_task.py --mcp  # 真实 MCP stdio
```

`memory_client` 会按以下顺序定位路由器：
`AGENT_MEMORY_ROUTER_PATH` → 已安装的 `memory_core` / `mcp_server` 模块 →
同级目录 → 当前工作目录。因此 pip 安装和“两个仓库并列”两种方式都能工作。

```bash
export AGENT_MEMORY_ROUTER_PATH=D:/agent-memory-router-v2
```

> `MEMORY_ROUTER_HOME` 仍作为旧版兼容入口保留，但 v3 推荐直接用
> `LongRunAgent(root=...)` / `MCPMemoryBackend(project_path=...)`。

### 在真实项目里启用

```bash
cd D:/my-project
agent-projects init
```

这会在项目根目录生成 `.mcp.json`、`.cursorrules`、skill、`.gitignore`，
并创建 `memory.db` / `raw_data/`。之后：

```python
agent = LongRunAgent(root="D:/my-project")
```

Python API 不依赖 `.mcp.json`，它会自己把 `--project_path` 传给 MCP 子进程；
`.mcp.json` 是给 Claude Code / Cursor 里的 Agent 用的。两者指向同一个项目。

## v3 新边界：单轮写租约

v2 的 `enable_writes()` 是持久开关：一旦解锁，后续轮次都能写。
v3 改成单轮租约，防止「一次放行后持续执行」：

- `TaskState.turn_index` 记录当前对话轮次；
- `enable_writes(原因)` 只把 `write_lease_turn` 绑定到当前轮次；
- `begin_turn()` / `end_turn()` / `checkpoint()` / `resume()` /
  `recover_from_memory()` 都会收回写权限；
- `require_writable()` 同时校验 `access_mode` 和 `write_lease_turn`，
  过期租约直接抛 `WriteGateViolation`。

```python
agent.enable_writes("方案确认")
agent.require_writable("改文件")        # OK，第 1 轮

agent.begin_turn("用户发来下一条消息")
agent.require_writable("继续改文件")    # 抛 WriteGateViolation

agent.enable_writes("新一轮方案确认")
agent.require_writable("继续改文件")    # OK，第 2 轮
```

宿主需要在每条新的用户消息开始时调用 `begin_turn()`；
`resume()` 已经自带一次 `begin_turn`，不要对同一条消息重复调用。

## 用法

```python
from workflow_manager import LongRunAgent

agent = LongRunAgent(root="D:/my-project")   # 状态 + 默认记忆库都绑定该项目

# 1. 启动：内部先 search_memory，再建状态；默认只读
started = agent.start_task("实现报价平台适配器")
print(started.summary)
print(started.memories)                 # 本项目命中的历史摘要
print(started.context)                  # 自动加载的原文（默认 1 条）

# 2. 调研完成，显式解锁写入
agent.enable_writes("已读完历史方案，进入实施")
agent.require_writable("修改 adapters/xometry.py")

# 3. 中断：CAS 提交 → journal → 归档 → 成功后才返回断点
checkpoint = agent.checkpoint(
    reason="token 预警",
    summary="完成 Xometry 只读探测器",
    next_step="接入 Protolabs",
    decisions=["先只读探测，不做登录自动化"],
)
print(checkpoint.text)                  # 最后一行是机器可读状态标记

# 4. 新进程恢复（同一个项目根）
agent = LongRunAgent(root="D:/my-project")
bundle = agent.resume()
print(bundle.state.status, bundle.state.next_step)

# 5. v3：resume 回到只读，继续写要重新授权
agent.enable_writes("恢复后确认继续")
agent.require_writable("继续修改 adapters/xometry.py")

# 6. 阶段归档 / 完成
agent.complete_phase("阶段2：接入 Xometry", "只读探测跑通",
                     decisions=["标记为需登录"], next_step="阶段3")
agent.finish("全部平台接入完成")
```

换机器、本地状态丢失时（恢复后同样是 `read_only`，写操作要重新授权）：

```python
agent = LongRunAgent(root="/new/machine")
bundle = agent.recover_from_memory("T_20261024_155703_2f9c")
agent.enable_writes("确认恢复后的下一步")
```

## 记忆后端

| 后端 | 用途 | 说明 |
|------|------|------|
| `MCPMemoryBackend`（默认） | 生产 / 跨进程 | 每次调用拉起 MCP stdio 子进程，带 `--project_path` |
| `LocalMemoryBackend` | 示例 / 同机 | 进程内 import `memory_core.configure(project_path)` |
| `InMemoryBackend` | 测试 | 带调用记录，可断言顺序 |

统一协议：`search / read_raw / save / link`。

```python
# 显式指定后端时，同样要传项目根
MCPMemoryBackend(project_path="D:/my-project")
LocalMemoryBackend(project_path="D:/my-project")

# v0.1 的 home= 仍然可用，等价于 project_path=
MCPMemoryBackend(home="D:/my-project")
```

`LocalMemoryBackend` 的项目根是模块级全局配置：同一 Python 进程内不要来回切换项目，
需要并行处理多个项目时用多个 `MCPMemoryBackend`（各自子进程）。

## 接入 Cursor / Claude Code

推荐直接用路由器的一键脚手架：

```bash
cd D:/my-project
agent-projects init
```

它生成的 `.mcp.json` 等价于：

```json
{
  "mcpServers": {
    "agent-memory-router": {
      "command": "C:/Python313/python.exe",
      "args": [
        "D:/agent-memory-router-v2/mcp_server.py",
        "--project_path",
        "D:/my-project"
      ],
      "env": {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

然后把 `.cursorrules` / `CLAUDE.md` 放进项目根目录。规则细则在 `rules/`，
两个标准作业流程在 `skills/auto-dev-workflow/SKILL.md`：

- `interrupted-task-recovery`：读记忆 → 校验状态机 → 按需读原文 → 恢复执行
- `phase-completion-archive`：阶段完成 → state CAS → 归档 → 清理 pending → 汇报

## 强制写门禁（Claude Code / Codex）

上面那些是**规则**。规则可以被忽略。要把单轮写租约变成真正的拦截，装一次门禁：

```bash
pip install -e .
agent-longrun hooks install                 # Claude Code
agent-longrun hooks install --cli codex     # Codex
agent-longrun hooks install --cli all       # 全部
```

### 每个 CLI 一个 profile

不同 CLI / Agent 的状态**必须隔离**。不隔离的话，你在 Claude Code 里
`/yes` 会顺带把 Codex 解锁 —— 两个 Agent 共享一把锁，谁都能替对方开门。

```text
<项目>/.longrun/claude/state.json    Claude Code 的租约
<项目>/.longrun/codex/state.json     Codex 的租约
```

每个 CLI 的启动器各自设好 `LONGRUN_PROFILE`，hook 据此读写自己的状态。

代码里对应 `StateStore(root, profile="codex")` 或
`LongRunAgent(root=..., profile="codex")`。不传 `profile` 时沿用
`<root>/.longrun/`，兼容旧布局。

profile 名只允许 `[A-Za-z0-9_.-]`，且不能是 `.` 或 `..` —— 它会被拼进
文件路径，必须挡住逃出 `.longrun/` 的写法。

它做三件事：

1. 在 `~/.claude/settings.json` 注册 `PreToolUse` / `UserPromptSubmit` /
   `SessionStart` 三个 hook，全部指向 `~/.local/share/longrun/hook.cmd`
2. 把运行时模块复制到 `~/.local/share/longrun/`（仓库移动或删除后仍能工作）
3. 生成 `~/.claude/commands/` 下的五个 slash command

之后在任意项目里：

```text
/longrun-init              初始化（只读）
/yes                       授权本轮写入
/no                        收回
/longrun-flash 30 改稿      30 分钟内连续可写
/longrun-off               关闭 flash
/yes -r "D:/other" 原因     授权外部项目（双方留痕）
```

**必须做成真实的 slash command**：Claude Code 会先解析 `/name`，未知命令
根本到不了 `UserPromptSubmit` hook。

### 三级授权

```text
/yes        单轮租约 —— 最高权限，连 git push / rm -rf 也放行
   ↓
flash       限时连续可写，危险操作仍禁止
   ↓
只读        全部拒绝
```

### 失败策略

门禁 **fail-closed**：状态文件读不到、hook 自身抛异常，一律拒绝写入。
出错就放行的门禁不算门禁。

### 已知限制

- 「危险操作」是特征匹配，不是 shell 解析器。它是下限，不是证明。
- hook 配置在会话启动时加载。安装前已开的会话不受管，需要重启。
- 不带 `-r` 时 `/yes` 只作用于当前工作目录。

## 设计要点

**为什么状态和记忆都绑定项目根？**
断点要恢复的是「这个项目的进度」。如果状态在 A、记忆在 B，`resume()` 会拿 A 的
`next_step` 去查 B 的历史，冲突时无法判断谁对。让两者共用 `root` 是最短的约束。

**为什么断点必须 CAS → 归档 → 才输出？**
state CAS 是唯一提交点。先写记忆，CAS 失败会留下 orphan 断点；先输出，归档失败会
让聊天记录成为唯一副本。固定顺序同时排除这两种失败。归档失败时 state 保持
`archive_pending`，由 `resume()` / `retry_pending_checkpoint()` 补档。

**为什么断点里要塞一行 JSON 标记？**
自然语言断点恢复时要靠模型「猜」状态。机器标记让 `recover_from_memory()`
可以精确重建 `TaskStatus / AccessMode / completed_steps`，不猜。

**为什么本地状态和记忆都要写？**
本地 `.longrun/state.json` 是热路径，快且原子，也是恢复的权威；记忆是冷备份，
跨机器、跨会话。恢复顺序是 `state → journal → memory`，不采用「最新记忆为准」，
因为已提交的 state 可能比归档副本更新。

**为什么默认只读？**
调研阶段最常见的破坏是「还没想清楚就改」。门禁把「确认方案」变成一个必须显式执行的动作，
同时把解锁原因写进 history，便于事后审计。

**为什么写权限要按轮次收回？**
持久 `writable` 的问题不是第一次授权，而是授权后的每一轮都能写：用户只批准了一个动作，
Agent 却在后续对话里持续改文件。单轮租约把「批准」变成一次可审计的、会过期的动作；
`begin_turn` / `end_turn` / `checkpoint` / `resume` 都是明确的收回点。

**为什么状态文件损坏要报错？**
静默当成「没有任务」，下一次 `start_task` 就会覆盖真实进度。宁可停下。

## 与两个上游项目的关系

| `engineering-workflow` | 本框架 |
|------------------------|--------|
| `pending / in_progress / waiting_verification / completed / blocked` | 扩展为 7 态，补 `paused` / `failed`，显式白名单流转 |
| `[务必完成 · 断点]` 文本格式 | `[LongRun Checkpoint]` + 机器可读标记 |
| token 耗尽自动续接 | `checkpoint(kind="interrupt")` + `resume()` |
| 「动手前询问」 | 单轮写租约 `read_only / writable` + `turn_index` |
| `project-profile.json` + `status.py` | `<项目根>/.longrun/state.json` + `StateStore` |
| CHANGELOG 同步 | 记忆归档（session / decision） |

| `agent-memory-router-v2` | 本框架 |
|-------------------------|--------|
| 项目级 `memory.db` + `raw_data/` | 用 `--project_path` / `project_path=` 绑定同一个根 |
| `search_memory` | `start_task` / `recover_from_memory` |
| `read_raw_data` | `hydrate` / `resume` 按需加载 |
| `save_memory` | `checkpoint` / `complete_phase` / `finish` / `save_decision` |
| `link_memory` | 决策与断点的 `related_to` 关系 |
| SQLite 索引 + `raw_data/` 冷热分离 | 原样复用，不重复实现 |

上游仓库不动，本框架通过协议层复用它们。

## 目录

```text
Agent-LongRun-Framework-v3/
├── state_machine.py        # 7 态状态机、单轮写租约、原子状态存储
├── memory_client.py        # 三种记忆后端（MCP / Local / InMemory），绑定项目根
├── workflow_manager.py     # LongRunAgent：start / checkpoint / resume / finish
├── cli.py                  # agent-longrun demo
├── tests/                  # 107 个行为测试（router 缺失时 1 个条件 skip）
├── examples/               # 中断恢复、阶段归档两个可运行示例
├── rules/                  # 四份可复用规则
├── skills/auto-dev-workflow/SKILL.md
├── .cursorrules
├── CLAUDE.md
├── README.md               # English
└── README.zh-CN.md         # 简体中文
```

## 安全：已关闭的两个公开靶子

V0.3 公开过两个 Agent 原生白帽靶子，V0.4 均已关闭：

- **断点标记注入。** `checkpoint()` 会转义用户可见文本以及 marker JSON 中的
  `<!--` / `-->`；`_parse_state_marker()` 只接受恰好一个 marker，多个 marker
  一律不信任。回归测试：
  `tests/test_v4_recovery.py::test_marker_injection_is_ignored`。
- **CAS 失败后的 orphan 断点。** state CAS 现在是唯一提交点，memory 在 CAS 之后
  才写；CAS 失败方既不写 memory，也不写 journal。回归测试：
  `tests/test_target2_orphan_checkpoint.py::test_cas_conflict_writes_no_archive_and_recovery_uses_committed_checkpoint`。

如果发现 v0.4 仍可绕过，请通过 GitHub Security Advisories / Private
vulnerability reporting 私下提交。同机、同用户下能替换
`.longrun/state.lock` 或直接修改 `.longrun/state.json` 的进程，仍不在应用层
威胁模型内。

## 测试

```bash
python -m pytest tests/ -q
```

覆盖的关键约束：

- 非法状态流转必须失败，终态无出口
- `start_task` 第一次后端调用必须是 `search`
- `checkpoint` 只在最后一次后端调用为 `save` 后返回；CAS 失败方不写 memory、
  不写 journal
- CAS 后归档失败时 state 保持 `archive_pending=true`，不返回断点；
  `resume` / `retry_pending_checkpoint` 可从 archive、journal 或降级重渲染补档
- 恢复顺序是 `state → journal → memory`；活动任务受保护，终态候选默认跳过，
  同一任务取最高 `commit_seq`
- 只读模式拦截写操作，`enable_writes` 后放行
- `enable_writes` 只对当前轮有效，`begin_turn` / `end_turn` / `checkpoint` /
  `resume` / `recover_from_memory` 都会收回
- 过期租约即使 `access_mode` 仍是 `writable` 也必须被拒绝
- 旧 v2 的 `writable` 状态在加载时自动降为 `read_only`
- 本地状态丢失后，能从断点机器标记重建任务
- 默认后端收到的 `project_path` 与 `root` 一致
- MCP 子进程参数必须包含 `--project_path <项目根>`
- 已安装 router 时能从 `site-packages` 找到模块；否则回退同级目录
- `agent-longrun demo` 端到端退出码为 0

## 已知限制

- `begin_turn()` 需要宿主在每条新用户消息开始时调用；框架本身看不到消息边界
- `resume()` / `recover_from_memory()` 已各含一次 `begin_turn`，不要重复调用
- 每次 MCP 调用都会拉起子进程，高频检索场景需要长连接或本地后端
- `LocalMemoryBackend` 的项目根是模块级全局配置，同一进程不能并行切项目
- 关键词提取是启发式的，没有语义向量
- 同一 `.longrun/` 的并发写由 `.longrun/state.lock` 串行化；
  遇到 `StateConflict` 说明另一写入者已胜出，应重新加载并对齐，不要拿旧快照盲目重试
- 目前是同步 API；异步场景需要线程池包装
- Windows 控制台需要 `PYTHONIOENCODING=utf-8`，示例已内置重配置

## License

MIT
