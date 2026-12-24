# CLAUDE.md · Agent-LongRun-Framework

本仓库把「执行状态机」与「MCP 记忆路由」耦合成一条长任务工作流。
Agent 在本仓库工作，或使用本框架执行任务时，必须遵守以下规则。

细则：`rules/00-entry.md`、`rules/01-memory-first.md`、`rules/02-checkpoint-archive.md`、`rules/03-execution-boundary.md`
技能：`skills/auto-dev-workflow/SKILL.md`
架构：`README.md`

## 项目边界（v0.4）

- 每个任务绑定一个**项目根**：`LongRunAgent(root=项目根)`
- 热状态：`<项目根>/.longrun/state.json`
- 待归档凭证：`<项目根>/.longrun/checkpoint_journal.json`（单槽）
- 冷记忆：`<项目根>/memory.db` 与 `<项目根>/raw_data/`
- MCP 子进程必须由 `MCPMemoryBackend(project_path=项目根)` 启动，
  参数带 `--project_path <项目根>`
- 一个任务只读写本项目记忆；需要跨项目时显式切换 `root`，不要混用两个库
- 默认后端与 `StateStore` 的项目根必须一致，否则 `resume()` 会读错历史
- state 是权威；memory 是归档。恢复顺序固定为 `state → journal → memory`

## 两条铁律

### 铁律一

**在处理任何长任务或涉及历史代码修改时，必须先调用 `search_memory` 检索相关上下文。**

### 铁律二

**在完成一个执行阶段或触发中断（如 token 预警）时，必须先完成 state 提交与
`save_memory` 归档，归档成功后才输出断点信息。**

v4 的 `checkpoint()` 已封装这个顺序：CAS 前不写记忆，CAS 后写 journal、
再写 memory。归档失败会抛 `CheckpointArchiveError`，不返回断点文本。

## 执行顺序（不可调换）

```text
start_task
  → search_memory（铁律一）
  → 建立状态 in_progress / read_only
  → 调研
  → enable_writes(原因)          # 只对当前轮有效
  → 实施
  → checkpoint / complete_phase
      → 收回写租约
      → 生成断点 + archive_pending=True
      → state CAS（唯一提交点）
      → 写 checkpoint_journal.json
      → save_memory（铁律二）
      → archive 成功后才清 pending、删 journal、输出断点
  → 下一条用户消息：begin_turn()（收回上一轮权限）
  → resume：state → journal → memory 修复 pending → read_only → 重新授权
```

- CAS 失败：不写 memory、不写 journal、不输出断点，抛 `StateConflict`
- CAS 成功但 archive 失败：state 保持 `archive_pending=True`，
  抛 `CheckpointArchiveError`；用 `resume()` 或
  `retry_pending_checkpoint()` 补档
- pending 时硬停写：`enable_writes` / `require_writable` / `save_decision` /
  `start_task` / 新 `checkpoint` 全部拒绝；`begin_turn` / `end_turn` /
  `status` / `disable_writes` 放行
- v3 `pending_checkpoint.json` 只读兼容：必须显式
  `retry_legacy_checkpoint()` 或 `clear(force=True)`

## 读写门禁（单轮写租约）

> Claude Code hook 层自 2026-12-24 起使用**会话级租约**（`session_state.py`）：
> 租约绑定 `session_id + turn_id + allowed_paths + allowed_ops + 过期/消费`；
> `/yes` 必须声明 `--path`，默认 `--op write_file`、`--scope session`；
> `--scope project` 必须显式 `--ttl`；`do_begin_turn` 只推进当前会话的 turn，
> 不再改写 canonical `state.json` 的 `access_mode/turn_index`。
> 下面的 `LongRunAgent` API 仍保留原有单轮写租约语义（Aigis 等调用方兼容）。

| 模式 | 用途 |
|------|------|
| `read_only`（默认） | 读取、检索、只读分析 |
| `writable` | 改文件、删除、提交、装依赖、外部副作用；**仅当前轮有效** |

- `enable_writes(原因)` 把 `write_lease_turn` 绑定到当前 `turn_index`
- `begin_turn()` / `end_turn()` / `checkpoint()` / `resume()` /
  `recover_from_memory()` 都会收回写权限
- 写操作前必须 `require_writable(动作)`；过期租约直接拒绝
- stale lease 被拒绝时，框架会先把 `read_only` 落盘，再抛
  `WriteGateViolation`
- `archive_pending=True` 时硬停写，直到补档完成
- `status()` 读磁盘，不返回缓存；门禁与查询看到同一份权威状态
- 不允许绕过门禁直接调用 Write/Edit
- 宿主必须在每条新用户消息开始时调用 `begin_turn()`；
  `resume()` 已自带一次，不要重复调用

## 状态机

`pending → in_progress → {paused, blocked, waiting_verification, completed, failed}`

- `paused` / `blocked` / `waiting_verification` 可回到 `in_progress`
- `completed` / `failed` 为终态
- 非法流转抛 `TransitionError`
- 未完成任务不允许被新任务覆盖

## 工具映射

| 动作 | MCP 工具 | Python |
|------|----------|--------|
| 查记忆 | `search_memory` | `agent.start_task()` / `_safe_search` |
| 读原文 | `read_raw_data` | `agent.resume()` / `recover_from_memory()` |
| 写断点/决策 | `save_memory` | `agent.checkpoint()` / `complete_phase()` / `finish()` / `save_decision()` |
| 补归档 | `save_memory` | `agent.retry_pending_checkpoint()` / `retry_legacy_checkpoint()` |
| 建关系 | `link_memory` | `save_decision(relates_to=...)` |

## 本仓库开发约定

- 修改源码前：复述边界 → 备份到 `.backups/{日期}_{关键词}/` → 写 `BUG_DESCRIPTION.md` → 征询确认
- 修改后：更新 `PROJECT_INDEX.md` 的修改历史
- 测试：`python -m pytest tests/ -q`，新增行为必须有测试
- 记忆路由器默认找同级的 `agent-memory-router-v2`，回退 v0.1；可用 `AGENT_MEMORY_ROUTER_PATH` 覆盖
- 改后端时要保证 `project_path` 被传给 `memory_core.configure()` 或 MCP `--project_path`
- 中文注释，代码标识符用英文
- 不把 `.longrun/`、`*.db`、`raw_data/` 提交进仓库

## 禁止

- 未检索记忆就下「无历史方案」结论
- 先输出断点再补写记忆
- 在 CAS 之前调用 `save_memory`（会产生 orphan 断点）
- archive/pending 未清时继续写文件、写新断点或写决策
- 只读模式下写文件
- 把一次 `enable_writes()` 当成持久开关，跨轮次继续写
- 把 A 项目的状态与 B 项目的记忆混在一起
- 用量化描述代替可验证结果（「基本完成」不算完成）
