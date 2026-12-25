"""Claude Code hook 入口：把会话级写租约变成真实的写门禁。

一个文件服务四种 hook 事件，按 stdin 里的 `hook_event_name` 分派：

    PreToolUse        写操作前校验会话级租约 / 项目租约 / flash
    PostToolUse       记录写入后的 after_hash（审计）
    UserPromptSubmit  处理 /yes /no /longrun-flash /longrun-off
    SessionStart      会话开始时提示当前门禁状态

设计约束：

* **按会话隔离。** 写租约绑定 session_id + turn_id；会话 B 的普通消息
  只推进 B 的 turn，不影响 A 的租约。会话标识来自 payload.session_id，
  回退依次为 transcript_path 哈希、环境变量、宿主进程祖先生成的 UUID。
* **fail-closed。** 读不到状态、会话身份、解析失败、代码抛异常，一律拒绝
  写操作。宁可挡住正常写入，也不能让门禁静默失效。
* **reason 只进审计。** 权限只认 session_id + turn_id + allowed_paths
  （realpath 规范化）+ allowed_ops + 未过期 + 未消费。
* **配置变更只警告不阻断。** `settings.json` 在会话启动后被改过时，
  当前会话可能仍按旧规则判断；强行拒绝会因时序误判打断工作，所以放行
  但明确告知用户重启。

安装：`agent-longrun hooks install`，见 longrun_install.py。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import audit_log
import flash_mode
import session_state
from session_state import SessionIdentity, SessionStore

try:
    import tts  # noqa: F401

    _HAS_TTS = True
except Exception:  # noqa: BLE001 - 缺依赖时静默降级
    tts = None  # type: ignore
    _HAS_TTS = False

WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"})

DEFAULT_FLASH_MINUTES = flash_mode.DEFAULT_MINUTES
PENDING_TTL_SECONDS = session_state.DEFAULT_PENDING_TTL_SECONDS

SETTINGS_PATH = Path.home() / ".claude" / "settings.json"

# Bash 命令里出现 LongRun hook 入口（脚本 / 启动器）即视为伪造授权事件。
# 授权指令只接受宿主派发的 UserPromptSubmit 事件，不能由 Agent 用 Bash 调起。
_HOOK_CALL_RE = re.compile(
    r"longrun_hook(?:\.py)?\b"
    r"|longrun[/\\](?:claude|codex)[/\\]hook\.(?:cmd|sh)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# 状态读取
# ---------------------------------------------------------------------------


def _utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def project_root(payload: dict[str, Any]) -> Path:
    """定位项目根：从 cwd 向上找到最近的 LongRun 项目根。

    不能只看 cwd：在父项目的子目录里运行时，子目录没有 state.json 会被
    当成「新项目」，从而绕过父项目的只读门禁。优先级：

    1. 最近的、含当前 profile 或 legacy 的 state.json / flash / sessions 的祖先；
    2. 最近的、含 .longrun 目录的祖先（兼容空壳/预建目录）；
    3. 都没有时回退到 cwd（/longrun-init 会在 cwd 建新项目）。
    """
    raw = payload.get("cwd") or os.getcwd()
    start = Path(str(raw)).expanduser().resolve()
    profile = current_profile()
    with_longrun_dir: Path | None = None
    for candidate in (start, *start.parents):
        base = candidate / ".longrun"
        if not base.is_dir():
            continue
        if with_longrun_dir is None:
            with_longrun_dir = candidate
        if profile:
            sdir = base / profile
            if (
                (sdir / "state.json").is_file()
                or (sdir / "flash").is_file()
                or (sdir / "sessions").is_dir()
            ):
                return candidate
        if (
            (base / "state.json").is_file()
            or (base / "flash").is_file()
            or (base / "sessions").is_dir()
        ):
            return candidate
    if with_longrun_dir is not None:
        return with_longrun_dir
    return start


def current_profile() -> str | None:
    """当前 CLI 的状态隔离键。

    每个 CLI / Agent 用不同 profile，各自的写租约互不影响。用环境变量
    `LONGRUN_PROFILE` 指定；安装器会给每个 CLI 的启动器设好默认值。
    """
    raw = (os.environ.get("LONGRUN_PROFILE") or "").strip()
    if not raw:
        return None
    return raw


def state_dir(root: Path, profile: str | None = None) -> Path:
    profile = profile if profile is not None else current_profile()
    base = root / ".longrun"
    return base / profile if profile else base


def load_state(root: Path, profile: str | None = None) -> dict[str, Any] | None:
    path = state_dir(root, profile) / "state.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def load_canonical_state(root: Path):
    """用 StateStore 读项目级 canonical state（TaskState 或 None）。"""
    from state_machine import StateStore

    return StateStore(root, profile=current_profile()).load()


def _turn_of(state: dict[str, Any] | None) -> int | None:
    if state is None:
        return None
    turn = state.get("turn_index")
    try:
        return int(turn) if turn is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 门禁判定辅助
# ---------------------------------------------------------------------------


def is_longrun_hook_call(command: str) -> bool:
    """Bash 命令是否在调用 LongRun hook 入口脚本。

    授权指令只接受宿主派发的 UserPromptSubmit 事件；Agent 通过 Bash 运行
    hook 脚本可以伪造事件载荷自我授权，所以必须在门禁层直接拒绝。
    """
    return bool(command.strip()) and bool(_HOOK_CALL_RE.search(command))


def _tool_op_and_target(tool: str, tool_input: dict[str, Any]) -> tuple[str | None, str | None]:
    if tool == "Bash":
        return "bash", None
    if tool in ("Write", "Edit", "MultiEdit"):
        value = tool_input.get("file_path")
        return "write_file", str(value) if value is not None else None
    if tool == "NotebookEdit":
        value = tool_input.get("notebook_path") or tool_input.get("file_path")
        return "write_file", str(value) if value is not None else None
    return None, None


def _file_sha256(path: str | None) -> str | None:
    if not path:
        return None
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _fmt_expires(lease: dict[str, Any] | None) -> str:
    if not isinstance(lease, dict):
        return "未知"
    try:
        ts = float(lease.get("expires_at"))
    except (TypeError, ValueError):
        return "未知"
    left = max(0, int(ts - time.time()))
    iso = lease.get("expires_at_iso") or ""
    return f"剩余 {left // 60} 分 {left % 60} 秒" + (f"（至 {iso}）" if iso else "")


def _relative_display(root: Path, path: str | None) -> str:
    if not path:
        return "(项目根)"
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def _pending_target_label(root: Path, pending: dict[str, Any]) -> str:
    op = str(pending.get("op") or "")
    if op == "bash":
        command = " ".join(str(pending.get("command") or "").split())
        return command[:160] or "(empty command)"
    return _relative_display(root, pending.get("target_realpath"))


def _pending_summary(root: Path, pending: dict[str, Any]) -> str:
    tool = str(pending.get("tool") or "?")
    op = str(pending.get("op") or "?")
    target = _pending_target_label(root, pending)
    if op == "bash":
        return f"{tool} / bash：{target}"
    return f"{tool} / write_file：{target}"


def _pending_notice(
    root: Path,
    pending: dict[str, Any],
    *,
    existing: bool = False,
) -> str:
    label = "已有待批准" if existing else "待批准"
    return (
        f"\n\n📋 {label}：{_pending_summary(root, pending)}\n"
        "输入 /yes 批准本轮写入，/no 取消。"
    )


def _maybe_record_pending(
    root: Path,
    ident: SessionIdentity | None,
    tool: str,
    tool_input: dict[str, Any],
    result: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """Record a pending human approval for an authorization-fixable denial."""
    if ident is None or result.get("allow") is not False:
        return None, False
    op = str(result.get("op") or "")
    if op not in ("write_file", "bash"):
        return None, False
    try:
        st = load_canonical_state(root)
    except Exception:  # noqa: BLE001 - fail closed, no pending when state unreadable
        return None, False
    if st is None or st.archive_pending or st.status.value != "in_progress":
        return None, False
    root_real = session_state.canonical_path(root)
    if op == "write_file":
        target = result.get("target_realpath")
        if not target:
            return None, False
        target_key = session_state.path_key(session_state.canonical_path(target, root))
        root_key = session_state.path_key(root_real)
        if not session_state.is_within_path(target_key, root_key):
            return None, False
        allowed_paths = [str(target)]
        allowed_ops = ["write_file"]
        command = ""
    else:
        allowed_paths = [root_real]
        allowed_ops = ["bash"]
        command = str(tool_input.get("command") or "")[:400]
    store = SessionStore(state_dir(root))
    with store.locked(ident.session_key):
        sess = store.load_session(ident, create=True)
        existing, _why = session_state.active_pending(
            sess,
            ident,
            task_id=str(st.task_id),
            task_epoch=st.task_epoch,
            root=root,
        )
        if existing is not None:
            return existing, False
        old = sess.get("pending_request")
        if isinstance(old, dict):
            session_state.consume_pending(old, "被新的拒绝请求替换")
        try:
            turn_id = int(sess.get("turn_index") or 0)
        except (TypeError, ValueError):
            turn_id = 0
        pending = session_state.make_pending_request(
            root=root,
            ident=ident,
            turn_id=turn_id,
            task_id=str(st.task_id),
            task_epoch=st.task_epoch,
            tool=tool,
            op=op,
            allowed_paths=allowed_paths,
            allowed_ops=allowed_ops,
            target_realpath=result.get("target_realpath"),
            command=command,
            reason="待批准写入请求",
            ttl_seconds=PENDING_TTL_SECONDS,
        )
        sess["pending_request"] = pending
        store.save_session(sess)
        return pending, True


def _evaluate_write(
    root: Path,
    ident: SessionIdentity | None,
    tool: str,
    tool_input: dict[str, Any],
) -> dict[str, Any]:
    """PreToolUse 的核心判定，返回结果字典（allow / reason / 审计字段）。"""
    result: dict[str, Any] = {
        "allow": False,
        "reason": "",
        "session_id": ident.session_id if ident else None,
        "turn_id": None,
        "lease_id": None,
        "scope": None,
        "op": None,
        "target_realpath": None,
        "before_hash": None,
    }
    if ident is None:
        result["reason"] = (
            "LongRun 门禁：无法识别当前会话（payload 缺少 session_id/transcript_path），"
            f"按 fail-closed 拒绝「{tool}」。"
        )
        return result

    op, raw_target = _tool_op_and_target(tool, tool_input)
    result["op"] = op or ""
    if op is None:
        result["reason"] = f"LongRun 门禁：未知的写工具「{tool}」，按 fail-closed 拒绝。"
        return result
    if raw_target is not None:
        result["target_realpath"] = session_state.canonical_path(raw_target, root)

    # 项目级 canonical task：任务身份与归档状态必须有效。
    st = load_canonical_state(root)
    if st is None:
        where = state_dir(root).relative_to(root).as_posix()
        profile = current_profile() or "default"
        result["reason"] = (
            f"LongRun 门禁：{root} 的 {profile} 配置没有活动任务"
            f"（{where}/state.json 不存在）。「{tool}」被拒绝。\n"
            "发送 /longrun-init 初始化，或 /yes --path <项目内路径> 授权。"
        )
        return result
    task_id = str(st.task_id)
    task_epoch = st.task_epoch
    if st.archive_pending:
        result["reason"] = (
            f"LongRun 门禁：任务 {task_id} 有断点待归档（archive_pending=true）。"
            f"「{tool}」被拒绝。先补档（resume / retry_pending_checkpoint）。"
        )
        return result
    if st.status.value != "in_progress":
        result["reason"] = (
            f"LongRun 门禁：任务 {task_id} 状态为 {st.status.value}，不是 in_progress。"
            f"「{tool}」被拒绝。发送 /yes 恢复执行态并授权。"
        )
        return result

    sdir = state_dir(root)
    store = SessionStore(sdir)
    sess = store.load_session(ident)
    try:
        result["turn_id"] = int(sess.get("turn_index") or 0)
    except (TypeError, ValueError):
        result["turn_id"] = 0

    lease, lease_why = session_state.session_lease_for(
        sess,
        ident,
        task_id=task_id,
        task_epoch=task_epoch,
        root=root,
    )
    candidates: list[tuple[dict[str, Any], bool]] = []
    if lease is not None:
        candidates.append((lease, False))
    for project_lease in session_state.active_project_leases(
        store, root, task_id=task_id, task_epoch=task_epoch
    ):
        candidates.append((project_lease, False))
    flash, flash_why = session_state.active_flash(sess)
    if flash is not None:
        candidates.append((flash, True))

    bash_command = str(tool_input.get("command") or "")
    deny_reasons: list[str] = []
    for grant, is_flash in candidates:
        why = session_state.grant_deny_reason(
            grant,
            op=op,
            target_path=result["target_realpath"],
            root=root,
            bash_command=bash_command,
            is_flash=is_flash,
        )
        if why is None:
            result["allow"] = True
            result["lease_id"] = str(grant.get("lease_id") or grant.get("flash_id") or "")
            result["scope"] = str(
                grant.get("scope") or ("flash" if is_flash else "session")
            )
            result["reason"] = str(grant.get("reason") or "")
            if op == "write_file" and result["target_realpath"]:
                result["before_hash"] = _file_sha256(result["target_realpath"])
            return result
        deny_reasons.append(why)
        if result["lease_id"] is None:
            result["lease_id"] = str(grant.get("lease_id") or grant.get("flash_id") or "")
            result["scope"] = str(grant.get("scope") or ("flash" if is_flash else "session"))

    if not candidates:
        detail = lease_why
        if flash_why and flash_why != "未开启 flash":
            detail += f"；flash：{flash_why}"
        result["reason"] = (
            f"LongRun 门禁：当前会话只读（turn {result['turn_id']}，{detail}）。"
            f"「{tool}」被拒绝。\n"
            "发送 /yes 批准待处理请求，或 /yes --path <项目内路径> 显式授权，"
            "或 /longrun-flash。"
        )
    else:
        unique = "; ".join(dict.fromkeys(deny_reasons))
        result["reason"] = (
            f"LongRun 门禁：当前租约不允许本次操作（{unique}）。「{tool}」被拒绝。"
        )
    return result


# ---------------------------------------------------------------------------
# 配置变更检测
# ---------------------------------------------------------------------------


def _session_stamp() -> Path:
    base = os.environ.get("TEMP") or os.environ.get("TMPDIR") or "/tmp"
    return Path(base) / f"longrun_session_{os.getppid()}.stamp"


def config_change_warning() -> str | None:
    """settings.json 是否在会话启动后被改过。

    方案 A：只警告，不阻断。配置变更既可能收紧也可能放宽；强行拒绝会因
    时序误判打断正常工作，静默又会让人误以为门禁还按新规则跑。
    """
    try:
        if not SETTINGS_PATH.is_file():
            return None
        stamp = _session_stamp()
        if not stamp.is_file():
            stamp.write_text(str(time.time()), encoding="utf-8")
            return None
        started = float(stamp.read_text(encoding="utf-8").strip() or time.time())
        if SETTINGS_PATH.stat().st_mtime > started:
            return (
                "⚠️ LongRun 提示：~/.claude/settings.json 在本次会话启动后被修改过，"
                "当前会话可能仍按旧规则判断权限。建议重启会话使改动生效。"
            )
    except (OSError, ValueError):
        return None
    return None


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def _write(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def emit_pre(decision: str, reason: str) -> None:
    _write(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        }
    )


def emit_context(text: str, event: str = "UserPromptSubmit") -> None:
    _write(
        {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
    )


def _audit(
    root: Path,
    action: str,
    reason: str = "",
    tool: str = "",
    paths: list[str] | None = None,
    turn: int | None = None,
    actor: Path | None = None,
    **extra: Any,
) -> None:
    try:
        audit_log.record(
            target=root,
            actor=actor,
            action=action,
            reason=reason,
            tool=tool,
            paths=paths,
            turn=turn,
            state_dir=state_dir(root),
            profile=current_profile(),
            **extra,
        )
    except Exception:  # noqa: BLE001 - 审计失败不阻断
        pass


# ---------------------------------------------------------------------------
# 授权动作（需要 LongRunAgent）
# ---------------------------------------------------------------------------


def _agent(root: Path, strict_memory: bool = False):
    """构造用于授权动作的 agent。

    这里用 `InMemoryBackend`，不用 `LocalMemoryBackend`：授权只需要建任务/
    恢复 canonical state，不需要写记忆库。
    """
    from memory_client import InMemoryBackend
    from workflow_manager import LongRunAgent

    return LongRunAgent(
        InMemoryBackend(),
        root=root,
        profile=current_profile(),
        strict_memory=False,
    )


def _ensure_active_task(root: Path) -> tuple[dict[str, Any] | None, str | None]:
    """确保 canonical task 存在且 in_progress；返回 (state_dict, error)。"""
    agent = _agent(root)
    try:
        state = agent.status()
    except Exception as exc:  # noqa: BLE001
        return None, f"读取任务状态失败：{type(exc).__name__}: {exc}"

    if state is None:
        try:
            agent.start_task(f"{root.name} 上的任务")
            state = agent.status()
        except Exception as exc:  # noqa: BLE001
            # 并发会话可能同时建任务：重新读盘，已有 in_progress 就复用。
            try:
                state = agent.status()
            except Exception:
                state = None
            if not state or state.get("status") != "in_progress":
                return None, f"创建任务失败：{type(exc).__name__}: {exc}"
    if state is None:
        return None, "无法读取任务状态"

    status = state.get("status")
    if status in ("completed", "failed"):
        return None, f"任务已处于终态（{status}），无法授权写入。"
    if state.get("archive_pending"):
        return None, (
            f"任务 {state.get('task_id')} 有断点待归档（archive_pending=true）；"
            "先补档（resume / retry_pending_checkpoint）再授权。"
        )
    if status != "in_progress":
        try:
            agent.resume()
        except Exception as exc:  # noqa: BLE001
            return None, f"恢复任务到 in_progress 失败：{type(exc).__name__}: {exc}"
        state = agent.status()
        if not state or state.get("status") != "in_progress":
            return None, "恢复任务后状态不是 in_progress。"
        if state.get("archive_pending"):
            return None, (
                f"任务 {state.get('task_id')} 有断点待归档（archive_pending=true）；"
                "先补档再授权。"
            )
    return state, None


def do_begin_turn(root: Path, actor: Path | None = None, ident: SessionIdentity | None = None) -> str:
    """只推进当前会话的 turn，并收回该会话自己的上一轮租约。

    不修改 canonical state，不碰其他会话，也不撤销项目级显式租约。
    """
    if ident is None:
        return ""
    store = SessionStore(state_dir(root))
    old_id: str | None = None
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        try:
            previous_turn = int(sess.get("turn_index") or 0)
        except (TypeError, ValueError):
            previous_turn = 0
        old = sess.get("active_lease")
        if isinstance(old, dict):
            old_id = str(old.get("lease_id") or "") or None
            session_state.consume_lease(old, "新轮次收回上一轮租约")
        old_pending = sess.get("pending_request")
        if isinstance(old_pending, dict):
            session_state.consume_pending(old_pending, "新轮次清除待批准请求")
        sess["pending_request"] = None
        sess["active_lease"] = None
        sess["access_mode"] = "read_only"
        sess["turn_index"] = previous_turn + 1 if previous_turn > 0 else 1
        store.save_session(sess)
        new_turn = int(sess["turn_index"])
    _audit(
        root,
        "turn",
        "新轮次，收回当前会话上一轮租约",
        actor=actor,
        session_id=ident.session_id,
        turn_id=new_turn,
        lease_id=old_id,
    )
    return ""


def _say(fn_name: str, *args) -> None:
    """播报关键时刻。任何失败都吞掉 —— TTS 不能影响门禁判定。"""
    if not _HAS_TTS:
        return
    try:
        getattr(tts, fn_name)(*args)
    except Exception:  # noqa: BLE001
        pass


def do_init(root: Path, actor: Path | None = None) -> str:
    agent = _agent(root)
    state = agent.status()
    if state is not None:
        return (
            f"ℹ️ LongRun：已有任务 {state.get('task_id')}"
            f"（{state.get('status')} / {state.get('access_mode')}），未重置。"
        )
    agent.start_task(f"{root.name} 上的任务")
    st = agent.status() or {}
    _audit(root, "init", turn=_turn_of(st), actor=actor)
    return (
        f"✅ LongRun 已初始化：任务 {st.get('task_id')}，"
        f"状态 {st.get('status')}，权限 {st.get('access_mode')}（只读）。\n"
        "要写入，发送 /yes --path <项目内路径>。"
    )


# -- 参数解析 ---------------------------------------------------------------


def _tokenize(text: str) -> list[str]:
    """按空白切分，但保留引号内的空格（Windows 路径常含空格）。"""
    tokens: list[str] = []
    buf: list[str] = []
    quote = ""
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
            else:
                buf.append(ch)
        elif ch in ("'", '"'):
            quote = ch
        elif ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def parse_target(rest: str, actor: Path) -> tuple[Path, str]:
    """解析 `-r/--root <路径>` 与剩余文本。

    不带 -r 时目标就是当前 cwd。路径含空格加引号：
        /yes -r "D:/some path" ...
    """
    tokens = _tokenize(rest)
    target: Path | None = None
    keep: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in ("-r", "--root") and i + 1 < len(tokens):
            target = Path(tokens[i + 1]).expanduser()
            i += 2
            continue
        if token.startswith("--root="):
            target = Path(token.split("=", 1)[1]).expanduser()
            i += 1
            continue
        keep.append(token)
        i += 1

    resolved = target if target is not None else actor
    if not resolved.is_absolute():
        resolved = actor / resolved
    return resolved.resolve(), " ".join(keep).strip()


_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600}


def parse_ttl(raw: str | None, default_seconds: int) -> tuple[int | None, str | None]:
    if raw is None:
        return default_seconds, None
    text = str(raw).strip().lower()
    if not text:
        return None, "TTL 不能为空"
    unit = 60  # 裸数字按分钟
    number = text
    if text[-1] in _DURATION_UNITS:
        unit = _DURATION_UNITS[text[-1]]
        number = text[:-1]
    try:
        value = float(number)
    except ValueError:
        return None, f"无法解析 TTL：{raw!r}（示例：30m / 1h / 600s）"
    seconds = int(value * unit)
    if seconds <= 0:
        return None, "TTL 必须大于 0"
    if seconds > session_state.MAX_TTL_SECONDS:
        return None, f"TTL 超过上限 {session_state.MAX_TTL_SECONDS // 60} 分钟"
    return seconds, None


def _resolve_allowed_paths(root: Path, raw_paths: list[str]) -> tuple[list[str], str | None]:
    if not raw_paths:
        return [], (
            "必须用 --path 声明可写路径（例如 --path handoff.txt 或 "
            "--path . 表示整个项目根）"
        )
    root_real = session_state.canonical_path(root)
    root_key = session_state.path_key(root_real)
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        text = str(raw).strip()
        if not text:
            continue
        candidate = session_state.canonical_path(text, root)
        ckey = session_state.path_key(candidate)
        if not session_state.is_within_path(ckey, root_key):
            return [], f"路径不在项目内：{raw}"
        if ckey not in seen:
            seen.add(ckey)
            out.append(candidate)
    if not out:
        return [], "未解析出任何有效路径"
    return out, None


def _resolve_ops(raw_ops: list[str]) -> tuple[list[str], str | None]:
    ops = [op.strip().lower() for op in (raw_ops or []) if op.strip()]
    if not ops:
        ops = list(session_state.DEFAULT_OPS)
    out: list[str] = []
    for op in ops:
        if op not in session_state.VALID_OPS:
            return [], f"未知操作：{op}（可用：{', '.join(session_state.VALID_OPS)}）"
        if op not in out:
            out.append(op)
    return out, None


def parse_yes_args(rest: str, actor: Path) -> tuple[dict[str, Any] | None, str | None]:
    tokens = _tokenize(rest)
    target: Path | None = None
    raw_paths: list[str] = []
    raw_ops: list[str] = []
    scope = "session"
    ttl_raw: str | None = None
    reason_parts: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-r", "--root"):
            if i + 1 >= len(tokens):
                return None, f"{tok} 需要路径"
            target = Path(tokens[i + 1]).expanduser()
            i += 2
            continue
        if tok.startswith("--root="):
            target = Path(tok.split("=", 1)[1]).expanduser()
            i += 1
            continue
        if tok in ("-p", "--path", "--allow"):
            if i + 1 >= len(tokens):
                return None, f"{tok} 需要路径"
            raw_paths.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--path=") or tok.startswith("--allow="):
            raw_paths.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok == "--op":
            if i + 1 >= len(tokens):
                return None, "--op 需要参数"
            raw_ops.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--op="):
            raw_ops.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok == "--scope":
            if i + 1 >= len(tokens):
                return None, "--scope 需要 session 或 project"
            scope = tokens[i + 1].strip().lower()
            i += 2
            continue
        if tok.startswith("--scope="):
            scope = tok.split("=", 1)[1].strip().lower()
            i += 1
            continue
        if tok == "--ttl":
            if i + 1 >= len(tokens):
                return None, "--ttl 需要时长"
            ttl_raw = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--ttl="):
            ttl_raw = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("--"):
            return None, f"未知参数：{tok}"
        reason_parts.append(tok)
        i += 1
    resolved = target if target is not None else actor
    if not resolved.is_absolute():
        resolved = actor / resolved
    return (
        {
            "target": resolved.resolve(),
            "paths": raw_paths,
            "ops": raw_ops,
            "scope": scope,
            "ttl_raw": ttl_raw,
            "reason": " ".join(reason_parts).strip(),
        },
        None,
    )


def parse_flash_args(rest: str, actor: Path) -> tuple[dict[str, Any] | None, str | None]:
    tokens = _tokenize(rest)
    target: Path | None = None
    raw_paths: list[str] = []
    raw_ops: list[str] = []
    reason_parts: list[str] = []
    minutes: int | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-r", "--root"):
            if i + 1 >= len(tokens):
                return None, f"{tok} 需要路径"
            target = Path(tokens[i + 1]).expanduser()
            i += 2
            continue
        if tok.startswith("--root="):
            target = Path(tok.split("=", 1)[1]).expanduser()
            i += 1
            continue
        if tok in ("-p", "--path", "--allow"):
            if i + 1 >= len(tokens):
                return None, f"{tok} 需要路径"
            raw_paths.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--path=") or tok.startswith("--allow="):
            raw_paths.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok == "--op":
            if i + 1 >= len(tokens):
                return None, "--op 需要参数"
            raw_ops.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--op="):
            raw_ops.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok.startswith("--"):
            return None, f"未知参数：{tok}"
        if minutes is None and tok.isdigit():
            minutes = int(tok)
            i += 1
            continue
        reason_parts.append(tok)
        i += 1
    resolved = target if target is not None else actor
    if not resolved.is_absolute():
        resolved = actor / resolved
    return (
        {
            "target": resolved.resolve(),
            "paths": raw_paths,
            "ops": raw_ops,
            "minutes": minutes,
            "reason": " ".join(reason_parts).strip(),
        },
        None,
    )


# -- /yes /no /flash /off ----------------------------------------------------


def do_yes(
    root: Path,
    reason: str = "",
    actor: Path | None = None,
    ident: SessionIdentity | None = None,
    opts: dict[str, Any] | None = None,
) -> str:
    if ident is None:
        return "❌ LongRun：无法识别当前会话，拒绝授权写入（fail-closed）。"
    opts = opts or {}
    from_pending = bool(opts.get("from_pending"))
    scope = str(opts.get("scope") or "session").lower()
    allowed_paths: list[str] = []
    ops: list[str] = []
    pending_info: dict[str, Any] | None = None
    ttl_raw: str | None = None

    if from_pending:
        if scope != "session":
            return "❌ LongRun：待批准请求只支持当前会话当前轮。"
        ttl_seconds = session_state.DEFAULT_SESSION_TTL_SECONDS
    else:
        if scope not in ("session", "project"):
            return f"❌ LongRun：--scope 只能是 session 或 project（收到 {scope!r}）。"
        ttl_raw = opts.get("ttl_raw")
        if scope == "project" and not ttl_raw:
            return "❌ LongRun：项目级租约必须显式带 --ttl（例如 --scope project --ttl 30m）。"
        ttl_seconds, err = parse_ttl(ttl_raw, session_state.DEFAULT_SESSION_TTL_SECONDS)
        if err:
            return f"❌ LongRun：{err}"

        allowed_paths, err = _resolve_allowed_paths(root, list(opts.get("paths") or []))
        if err:
            return (
                f"❌ LongRun：{err}。\n"
                "用法：/yes 批准待处理请求；或 /yes --path <项目内路径>... "
                "[--op write_file] [--op bash] [--scope session] [--ttl 30m] [原因]"
            )
        ops, err = _resolve_ops(list(opts.get("ops") or []))
        if err:
            return f"❌ LongRun：{err}"
        if "bash" in ops:
            root_key = session_state.path_key(session_state.canonical_path(root))
            allowed_keys = {session_state.path_key(p) for p in allowed_paths}
            if root_key not in allowed_keys:
                return (
                    "❌ LongRun：Bash 不受路径约束；授权 bash 必须同时把项目根加入路径"
                    "（--path .）。"
                )
        reason = (reason or "").strip() or "用户 /yes 授权"

    state, err = _ensure_active_task(root)
    if err:
        _audit(
            root,
            "deny",
            err.split("\n")[0],
            actor=actor,
            session_id=ident.session_id,
            scope=scope,
        )
        return f"❌ LongRun：{err}"
    task_id = str(state.get("task_id") or "")
    task_epoch = state.get("task_epoch")

    store = SessionStore(state_dir(root))
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        if from_pending:
            candidate, why = session_state.active_pending(
                sess,
                ident,
                task_id=task_id,
                task_epoch=task_epoch,
                root=root,
            )
            if candidate is None:
                old_pending = sess.get("pending_request")
                if isinstance(old_pending, dict):
                    session_state.consume_pending(old_pending, f"失效：{why}")
                    sess["pending_request"] = None
                    store.save_session(sess)
                _audit(
                    root,
                    "deny",
                    f"没有有效的待批准请求：{why}",
                    actor=actor,
                    session_id=ident.session_id,
                )
                return (
                    f"❌ LongRun：没有有效的待批准请求（{why}）。\n"
                    "让 Agent 重新发起写入请求，或用 /yes --path <项目内路径> 显式授权。"
                )
            allowed_paths, err = _resolve_allowed_paths(
                root, list(candidate.get("allowed_paths") or [])
            )
            if err:
                session_state.consume_pending(candidate, f"无效：{err}")
                sess["pending_request"] = None
                store.save_session(sess)
                return f"❌ LongRun：待批准请求路径无效（{err}），已清除。"
            ops, err = _resolve_ops(list(candidate.get("allowed_ops") or []))
            if err:
                session_state.consume_pending(candidate, f"无效：{err}")
                sess["pending_request"] = None
                store.save_session(sess)
                return f"❌ LongRun：待批准请求操作无效（{err}），已清除。"
            if "bash" in ops:
                root_key = session_state.path_key(session_state.canonical_path(root))
                allowed_keys = {session_state.path_key(p) for p in allowed_paths}
                if root_key not in allowed_keys:
                    session_state.consume_pending(candidate, "无效：bash 缺少项目根路径")
                    sess["pending_request"] = None
                    store.save_session(sess)
                    return "❌ LongRun：待批准请求的 bash 范围无效，已清除。"
            scope = "session"
            ttl_seconds = session_state.DEFAULT_SESSION_TTL_SECONDS
            reason = f"用户 /yes 批准待处理请求：{_pending_summary(root, candidate)}"
            session_state.consume_pending(candidate, "用户 /yes 批准")
            sess["pending_request"] = None
            pending_info = candidate
        else:
            old_pending = sess.get("pending_request")
            if isinstance(old_pending, dict):
                session_state.consume_pending(old_pending, "被新的 /yes 替换")
                sess["pending_request"] = None

        old = sess.get("active_lease")
        old_id = old.get("lease_id") if isinstance(old, dict) else None
        if isinstance(old, dict):
            session_state.consume_lease(old, "被新的 /yes 替换")
        try:
            previous_turn = int(sess.get("turn_index") or 0)
        except (TypeError, ValueError):
            previous_turn = 0
        sess["turn_index"] = previous_turn + 1
        lease = session_state.make_lease(
            root=root,
            ident=ident,
            turn_id=int(sess["turn_index"]),
            task_id=task_id,
            task_epoch=task_epoch,
            reason=reason,
            allowed_paths=allowed_paths,
            allowed_ops=ops,
            scope=scope,
            ttl_seconds=int(ttl_seconds or session_state.DEFAULT_SESSION_TTL_SECONDS),
        )
        if scope == "session":
            sess["active_lease"] = lease
            sess["access_mode"] = "writable"
        else:
            sess["active_lease"] = None
            sess["access_mode"] = "read_only"
        store.save_session(sess)
        turn_id = int(sess["turn_index"])

    if scope == "project":
        with store.project_locked():
            data = store.load_project_leases()
            now = time.time()
            kept: list[dict[str, Any]] = []
            for item in data.get("leases") or []:
                if not isinstance(item, dict) or item.get("consumed"):
                    continue
                try:
                    if float(item.get("expires_at")) <= now:
                        continue
                except (TypeError, ValueError):
                    continue
                kept.append(item)
            kept.append(lease)
            data["leases"] = kept
            store.save_project_leases(
                data,
                expected_revision=int(data.get("revision") or 0),
            )

    highlight = scope == "project"
    pending_id = str(pending_info.get("pending_id") or "") if pending_info else None
    pending_tool = str(pending_info.get("tool") or "") if pending_info else None
    pending_target = (
        _pending_target_label(root, pending_info) if pending_info else None
    )
    _audit(
        root,
        "yes",
        reason,
        actor=actor,
        session_id=ident.session_id,
        turn_id=turn_id,
        lease_id=lease["lease_id"],
        scope=scope,
        highlight=highlight,
        allowed_paths=allowed_paths,
        allowed_ops=ops,
        pending_id=pending_id,
        pending_tool=pending_tool,
        pending_target=pending_target,
        approval_source="pending" if pending_info else "explicit",
    )
    scope_text = "项目级租约（显式跨会话共享）" if scope == "project" else "当前会话当前轮"
    replaced = f"；已关闭旧租约 {old_id[:12]}" if old_id else ""
    warn = (
        "\n⚠️ 审计高亮：项目级租约在有效期内对所有会话可用，且受 allowed_paths/allowed_ops 限制。"
        if scope == "project"
        else ""
    )
    if pending_info:
        return (
            f"✅ LongRun：已批准待处理请求（轮次 {turn_id}，会话 {ident.session_id}，"
            f"租约 {lease['lease_id'][:12]}{replaced}）。\n"
            f"范围：{scope_text}；路径：{', '.join(allowed_paths)}；"
            f"操作：{', '.join(ops)}；有效期：{_fmt_expires(lease)}。\n"
            "写入完成后应 checkpoint() 收回租约。"
        )
    return (
        f"✅ LongRun：本轮已授权（轮次 {turn_id}，会话 {ident.session_id}，"
        f"租约 {lease['lease_id'][:12]}{replaced}）。\n"
        f"范围：{scope_text}；路径：{', '.join(allowed_paths)}；"
        f"操作：{', '.join(ops)}；有效期：{_fmt_expires(lease)}。\n"
        "写入完成后应 checkpoint() 收回租约。" + warn
    )


def do_no(root: Path, actor: Path | None = None, ident: SessionIdentity | None = None) -> str:
    if ident is None:
        return "❌ LongRun：无法识别当前会话，无法收回租约。"
    store = SessionStore(state_dir(root))
    revoked: list[str] = []
    turn_id: int | None = None
    pending_id: str | None = None
    cancelled_pending = False
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        try:
            turn_id = int(sess.get("turn_index") or 0)
        except (TypeError, ValueError):
            turn_id = 0
        old = sess.get("active_lease")
        if isinstance(old, dict) and not old.get("consumed"):
            session_state.consume_lease(old, "用户 /no 收回")
            revoked.append(str(old.get("lease_id") or ""))
        old_pending = sess.get("pending_request")
        if isinstance(old_pending, dict):
            pending_id = str(old_pending.get("pending_id") or "") or None
            if not old_pending.get("consumed"):
                session_state.consume_pending(old_pending, "用户 /no 取消")
                cancelled_pending = True
        sess["pending_request"] = None
        sess["active_lease"] = None
        sess["access_mode"] = "read_only"
        store.save_session(sess)

    with store.project_locked():
        data = store.load_project_leases()
        changed = False
        revision = int(data.get("revision") or 0)
        for lease in data.get("leases") or []:
            if (
                isinstance(lease, dict)
                and lease.get("scope") == "project"
                and lease.get("session_id") == ident.session_id
                and not lease.get("consumed")
            ):
                session_state.consume_lease(lease, "签发会话 /no 收回")
                revoked.append(str(lease.get("lease_id") or ""))
                changed = True
        if changed:
            store.save_project_leases(data, expected_revision=revision)

    revoked = [item for item in revoked if item]
    _audit(
        root,
        "no",
        "用户 /no 收回",
        actor=actor,
        session_id=ident.session_id,
        turn_id=turn_id,
        lease_id=revoked[0] if revoked else None,
        pending_id=pending_id,
        approval_source="no",
    )
    if not revoked and not cancelled_pending:
        return "ℹ️ 当前会话没有可收回的写租约（flash 不受 /no 影响，需 /longrun-off）。"
    if not revoked:
        return "✅ LongRun：已取消待批准请求，当前保持只读。"
    if cancelled_pending:
        return (
            "✅ LongRun：已取消待批准请求并收回当前会话写权限（关闭租约："
            + ", ".join(item[:12] for item in revoked)
            + "）。当前为只读。"
        )
    return (
        "✅ LongRun：已收回当前会话的写权限（关闭租约："
        + ", ".join(item[:12] for item in revoked)
        + "）。当前为只读。"
    )


def do_flash(
    root: Path,
    opts: dict[str, Any] | None = None,
    actor: Path | None = None,
    ident: SessionIdentity | None = None,
) -> str:
    if ident is None:
        return "❌ LongRun：无法识别当前会话，拒绝开启 flash（fail-closed）。"
    opts = opts or {}
    minutes_raw = opts.get("minutes")
    minutes = DEFAULT_FLASH_MINUTES if minutes_raw is None else int(minutes_raw)
    minutes = max(1, min(flash_mode.MAX_MINUTES, minutes))
    raw_paths = list(opts.get("paths") or [])
    if raw_paths:
        allowed_paths, err = _resolve_allowed_paths(root, raw_paths)
        if err:
            return f"❌ LongRun：{err}"
        default_ops = ["write_file"]
    else:
        allowed_paths, err = _resolve_allowed_paths(root, ["."])
        if err:
            return f"❌ LongRun：{err}"
        # 兼容旧 flash：默认项目内持续可写（write_file + bash），但仍是 session 级。
        default_ops = ["write_file", "bash"]
    ops, err = _resolve_ops(list(opts.get("ops") or []) or default_ops)
    if err:
        return f"❌ LongRun：{err}"
    if "bash" in ops:
        root_key = session_state.path_key(session_state.canonical_path(root))
        if root_key not in {session_state.path_key(p) for p in allowed_paths}:
            return (
                "❌ LongRun：Bash 不受路径约束；授权 bash 必须同时把项目根加入路径"
                "（--path .）。"
            )

    now = time.time()
    expires = now + minutes * 60
    flash = {
        "flash_id": uuid.uuid4().hex,
        "session_id": ident.session_id,
        "scope": "session",
        "allowed_paths": allowed_paths,
        "allowed_ops": ops,
        "reason": str(opts.get("reason") or "") or "用户 /longrun-flash",
        "minutes": minutes,
        "started_at": now,
        "expires_at": float(expires),
        "expires_at_iso": datetime.fromtimestamp(expires, tz=timezone.utc).isoformat(
            timespec="seconds"
        ),
        "consumed": False,
    }
    store = SessionStore(state_dir(root))
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        sess["flash"] = flash
        store.save_session(sess)
        turn_id = int(sess.get("turn_index") or 0)
    try:
        (state_dir(root) / "flash").unlink(missing_ok=True)
    except OSError:
        pass
    reason = str(opts.get("reason") or "")
    _audit(
        root,
        "flash",
        reason,
        actor=actor,
        session_id=ident.session_id,
        turn_id=turn_id,
        lease_id=flash["flash_id"],
        scope="session",
        allowed_paths=allowed_paths,
        allowed_ops=ops,
    )
    suffix = f"（原因：{reason}）" if reason else ""
    return (
        f"⚠️ LongRun FLASH 已开启{suffix}：{minutes} 分钟内本会话可连续写入，"
        "无需每轮 /yes。\n"
        f"会话：{ident.session_id}；路径：{', '.join(allowed_paths)}；"
        f"操作：{', '.join(ops)}。\n"
        "危险操作（git push、rm -rf、注册表、磁盘等）在 flash 下仍禁止，需要 /yes。\n"
        "结束请发送 /longrun-off；超时自动失效。"
    )


def do_off(root: Path, actor: Path | None = None, ident: SessionIdentity | None = None) -> str:
    removed = False
    turn_id: int | None = None
    if ident is not None:
        store = SessionStore(state_dir(root))
        with store.locked(ident.session_key):
            sess = store.load_session(ident)
            try:
                turn_id = int(sess.get("turn_index") or 0)
            except (TypeError, ValueError):
                turn_id = 0
            if isinstance(sess.get("flash"), dict):
                removed = True
            sess["flash"] = None
            store.save_session(sess)
    try:
        legacy = state_dir(root) / "flash"
        if legacy.is_file():
            legacy.unlink()
            removed = True
    except OSError:
        pass
    if removed:
        _audit(
            root,
            "off",
            actor=actor,
            session_id=ident.session_id if ident else None,
            turn_id=turn_id,
        )
        return "✅ LongRun FLASH 已关闭，恢复为严格模式（每次写入需要 /yes）。"
    return "ℹ️ 当前会话没有开启 flash 模式。"


# ---------------------------------------------------------------------------
# 事件分派
# ---------------------------------------------------------------------------


def handle_pre_tool_use(payload: dict[str, Any]) -> int:
    tool = str(payload.get("tool_name") or "")
    if tool not in WRITE_TOOLS:
        return 0

    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    if tool == "Bash" and is_longrun_hook_call(str(tool_input.get("command") or "")):
        # 授权指令只接受宿主派发的 UserPromptSubmit 事件；Agent 不能借 Bash
        # 调用 hook 脚本给自己开权限（即使当前有 flash / 租约也不需要）。
        reason = (
            "LongRun 门禁：授权指令只能由用户消息触发（UserPromptSubmit hook），"
            "不能用 Bash 调用 LongRun hook 脚本。「Bash」被拒绝。"
        )
        try:
            root = project_root(payload)
            ident = session_state.resolve_session_identity(payload, state_dir(root))
            _audit(
                root,
                "deny",
                reason,
                tool,
                audit_log.extract_paths(tool, tool_input),
                session_id=ident.session_id if ident else None,
            )
        except Exception:  # noqa: BLE001 - 审计失败不影响拒绝
            pass
        emit_pre("deny", reason)
        return 0

    try:
        root = project_root(payload)
        sdir = state_dir(root)
        ident = session_state.resolve_session_identity(payload, sdir)
        warning = config_change_warning()
        result = _evaluate_write(root, ident, tool, tool_input)
        paths = audit_log.extract_paths(tool, tool_input)
        common = {
            "session_id": result.get("session_id"),
            "turn_id": result.get("turn_id"),
            "lease_id": result.get("lease_id"),
            "target_realpath": result.get("target_realpath"),
            "op": result.get("op"),
            "scope": result.get("scope"),
        }
        if not result["allow"]:
            pending = None
            pending_existing = False
            try:
                pending, created = _maybe_record_pending(
                    root, ident, tool, tool_input, result
                )
                pending_existing = pending is not None and not created
            except Exception:  # noqa: BLE001 - pending is best effort, deny stays
                pending = None
            if pending is not None:
                common["pending_id"] = str(pending.get("pending_id") or "")
                common["pending_tool"] = tool
                common["pending_target"] = _pending_target_label(root, pending)
                common["approval_source"] = (
                    "pending-existing" if pending_existing else "pending-created"
                )
            _audit(root, "deny", result["reason"].split("\n")[0], tool, paths, **common)
            reason_text = result["reason"]
            if pending is not None:
                reason_text += _pending_notice(
                    root, pending, existing=pending_existing
                )
            emit_pre("deny", reason_text + (f"\n\n{warning}" if warning else ""))
            return 0

        _audit(
            root,
            "write",
            result.get("reason") or "",
            tool,
            paths,
            before_hash=result.get("before_hash"),
            **common,
        )
        if warning:
            emit_pre("allow", warning)
        return 0
    except Exception as exc:  # noqa: BLE001 - fail closed
        try:
            emit_pre(
                "deny",
                "LongRun 门禁无法读取状态/会话，按 fail-closed 拒绝本次写操作："
                f"{type(exc).__name__}: {exc}",
            )
        except Exception:  # noqa: BLE001
            pass
        return 0


def handle_post_tool_use(payload: dict[str, Any]) -> int:
    """写入完成后补记 after_hash 与租约信息（只审计，不做放行判断）。"""
    tool = str(payload.get("tool_name") or "")
    if tool not in WRITE_TOOLS:
        return 0
    try:
        tool_input = payload.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            tool_input = {}
        root = project_root(payload)
        sdir = state_dir(root)
        ident = session_state.resolve_session_identity(payload, sdir)
        if ident is None:
            return 0
        op, raw_target = _tool_op_and_target(tool, tool_input)
        target_real = (
            session_state.canonical_path(raw_target, root)
            if raw_target is not None
            else None
        )
        before_entry = audit_log.find_last_write(
            sdir,
            session_id=ident.session_id,
            target_realpath=target_real,
            tool=tool,
        )
        after_hash = _file_sha256(target_real) if target_real else None
        store = SessionStore(sdir)
        sess = store.load_session(ident)
        st = None
        try:
            st = load_canonical_state(root)
        except Exception:  # noqa: BLE001
            st = None
        task_id = str(st.task_id) if st is not None else None
        task_epoch = st.task_epoch if st is not None else None
        lease, _ = session_state.session_lease_for(
            sess, ident, task_id=task_id, task_epoch=task_epoch, root=root
        )
        if lease is None and task_id is not None:
            pls = session_state.active_project_leases(
                store, root, task_id=task_id, task_epoch=task_epoch
            )
            lease = pls[0] if pls else None
        before = before_entry or {}
        _audit(
            root,
            "write_result",
            str(before.get("reason") or ""),
            tool,
            audit_log.extract_paths(tool, tool_input),
            session_id=ident.session_id,
            turn_id=int(sess.get("turn_index") or 0),
            lease_id=str(before.get("lease_id") or (lease or {}).get("lease_id") or ""),
            target_realpath=target_real,
            op=op or "",
            before_hash=before.get("before_hash"),
            after_hash=after_hash,
            scope=str(before.get("scope") or (lease or {}).get("scope") or ""),
        )
    except Exception:  # noqa: BLE001 - 审计失败不阻断
        pass
    return 0


def _cross_note(target: Path, actor: Path) -> str:
    if target == actor:
        return ""
    return f"\n（跨项目：发起方 {actor}，目标 {target}，双方已写入 audit.jsonl）"


def do_tts(root: Path, head: str, arg: str) -> str:
    """/tts-* 命令组。状态存 <状态目录>/tts.json，按 CLI profile 隔离。"""
    if not _HAS_TTS:
        return "❌ 语音模块不可用（缺少 edge-tts 依赖）。"

    sdir = state_dir(root)
    cfg = tts.load_config(sdir)

    if head == "/tts-on":
        cfg["enabled"] = True
        tts.save_config(sdir, cfg)
        return "✅ 语音播报已开启"
    if head == "/tts-off":
        cfg["enabled"] = False
        tts.save_config(sdir, cfg)
        return "✅ 语音播报已关闭"
    if head == "/tts-test":
        tts.say_test(sdir)
        return "🔊 正在试听"
    if head == "/tts-status":
        voice = cfg.get("voice", "")
        state = "开启" if cfg.get("enabled", True) else "关闭"
        return (
            f"语音播报：{state}\n"
            f"音色：{voice}\n"
            f"语速：{cfg.get('rate')}\n"
            f"音调：{cfg.get('pitch')}"
        )
    if head == "/tts-voice":
        name = arg.strip().lower()
        if not name:
            return "可用音色：" + ", ".join(tts.VOICES)
        if name in tts.VOICES:
            cfg["voice"] = tts.VOICES[name]
        elif name.endswith("neural"):
            cfg["voice"] = arg.strip()
        else:
            return f"未知音色 {name}。可用：" + ", ".join(tts.VOICES)
        tts.save_config(sdir, cfg)
        tts.speak("音色已切换", sdir)
        return f"✅ 音色已切换到 {cfg['voice']}"
    if head == "/tts-rate":
        value = arg.strip() or "-5%"
        if not value.endswith("%"):
            value += "%"
        if not value.startswith(("+", "-")):
            value = "+" + value
        cfg["rate"] = value
        tts.save_config(sdir, cfg)
        tts.speak("语速已调整", sdir)
        return f"✅ 语速已设为 {value}"
    if head == "/tts-pitch":
        value = arg.strip() or "+0Hz"
        if not value.lower().endswith("hz"):
            value += "Hz"
        if not value.startswith(("+", "-")):
            value = "+" + value
        cfg["pitch"] = value
        tts.save_config(sdir, cfg)
        tts.speak("音调已调整", sdir)
        return f"✅ 音调已设为 {value}"

    return (
        "用法：/tts-on | /tts-off | /tts-test | /tts-status\n"
        "      /tts-voice <xiaoxiao|yunxi|yunyang|yunjian|xiaoyi>\n"
        "      /tts-rate <-50%..+50%> | /tts-pitch <-20Hz..+20Hz>"
    )


def _say_received(root: Path, ident: SessionIdentity | None = None) -> None:
    """收到任务时播报能否写入。只报状态，不念用户输入。"""
    if not _HAS_TTS:
        return
    try:
        sess: dict[str, Any] = {}
        writable = False
        turn: int | None = None
        flash_left = 0
        if ident is not None:
            store = SessionStore(state_dir(root))
            sess = store.load_session(ident)
            try:
                turn = int(sess.get("turn_index") or 0)
            except (TypeError, ValueError):
                turn = 0
            st = None
            try:
                st = load_canonical_state(root)
            except Exception:  # noqa: BLE001
                st = None
            task_id = str(st.task_id) if st is not None else None
            task_epoch = st.task_epoch if st is not None else None
            lease, _ = session_state.session_lease_for(
                sess, ident, task_id=task_id, task_epoch=task_epoch, root=root
            )
            flash, _ = session_state.active_flash(sess)
            writable = lease is not None or flash is not None
            if not writable and task_id is not None:
                writable = bool(
                    session_state.active_project_leases(
                        store, root, task_id=task_id, task_epoch=task_epoch
                    )
                )
            if flash is not None:
                try:
                    flash_left = max(0, int(float(flash.get("expires_at")) - time.time()))
                except (TypeError, ValueError):
                    flash_left = 0
        tts.say_received(state_dir(root), writable, turn, flash_left)
    except Exception:  # noqa: BLE001
        pass


def handle_stop(payload: dict[str, Any]) -> int:
    """会话/本轮结束时播报摘要。"""
    if not _HAS_TTS:
        return 0
    try:
        root = project_root(payload)
        state = load_state(root)
        summary = ""
        if state is not None:
            desc = str(state.get("description") or "").strip()
            next_step = str(state.get("next_step") or "").strip()
            summary = next_step or desc
            if len(summary) > 40:
                summary = summary[:40] + "…"
        tts.say_done(state_dir(root), summary)
    except Exception:  # noqa: BLE001
        pass
    return 0


def handle_user_prompt(payload: dict[str, Any]) -> int:
    prompt = str(payload.get("prompt") or "").strip()
    head, _, rest = prompt.partition(" ")
    head = head.lower()
    actor = project_root(payload)
    ident = session_state.resolve_session_identity(payload, state_dir(actor))

    # 普通消息：只推进当前会话的 turn，收回该会话上一轮租约。
    # `/yes` / `/no` / `/longrun-*` 是授权指令，不按普通消息推进。
    if not head.startswith("/"):
        do_begin_turn(actor, actor, ident)
        _say_received(actor, ident)
        return 0
    command_words = (
        "/yes",
        "/no",
        "/longrun-init",
        "/longrun-flash",
        "/longrun-off",
    )
    is_config = head.startswith("/tts-")
    if head not in command_words and not is_config:
        do_begin_turn(actor, actor, ident)
        _say_received(actor, ident)
        return 0

    try:
        if head == "/yes":
            if not rest.strip():
                if ident is None:
                    emit_context(
                        "❌ LongRun：无法识别当前会话（payload 缺少 session_id/"
                        "transcript_path），拒绝授权写入（fail-closed）。"
                    )
                    return 0
                text = do_yes(actor, "", actor, ident, {"from_pending": True})
                emit_context(text + _cross_note(actor, actor))
                return 0
            opts, err = parse_yes_args(rest.strip(), actor)
            if err or opts is None:
                emit_context(f"❌ LongRun：{err or '参数解析失败'}")
                return 0
            target = opts["target"]
            if not target.is_dir():
                emit_context(f"❌ LongRun：目标项目不存在 {target}")
                return 0
            if ident is None:
                emit_context(
                    "❌ LongRun：无法识别当前会话（payload 缺少 session_id/"
                    "transcript_path），拒绝授权写入（fail-closed）。"
                )
                return 0
            text = do_yes(target, opts.get("reason") or "", actor, ident, opts)
            emit_context(text + _cross_note(target, actor))

        elif head == "/no":
            target, _ = parse_target(rest.strip(), actor)
            emit_context(do_no(target, actor, ident) + _cross_note(target, actor))

        elif head == "/longrun-init":
            target, _ = parse_target(rest.strip(), actor)
            if not target.is_dir():
                emit_context(f"❌ LongRun：目标项目不存在 {target}")
                return 0
            emit_context(do_init(target, actor) + _cross_note(target, actor))

        elif head == "/longrun-flash":
            opts, err = parse_flash_args(rest.strip(), actor)
            if err or opts is None:
                emit_context(f"❌ LongRun：{err or '参数解析失败'}")
                return 0
            target = opts["target"]
            if not target.is_dir():
                emit_context(f"❌ LongRun：目标项目不存在 {target}")
                return 0
            if ident is None:
                emit_context(
                    "❌ LongRun：无法识别当前会话，拒绝开启 flash（fail-closed）。"
                )
                return 0
            emit_context(do_flash(target, opts, actor, ident) + _cross_note(target, actor))

        elif head.startswith("/tts"):
            target, _ = parse_target(rest.strip(), actor)
            emit_context(do_tts(target, head, rest.strip()) + _cross_note(target, actor))

        elif head == "/longrun-off":
            target, _ = parse_target(rest.strip(), actor)
            emit_context(do_off(target, actor, ident) + _cross_note(target, actor))
    except Exception as exc:  # noqa: BLE001
        emit_context(f"❌ LongRun 操作失败：{type(exc).__name__}: {exc}")
    return 0


def handle_session_start(payload: dict[str, Any]) -> int:
    try:
        root = project_root(payload)
        sdir = state_dir(root)
        ident = session_state.resolve_session_identity(payload, sdir)
        st = None
        try:
            st = load_canonical_state(root)
        except Exception:  # noqa: BLE001
            st = None
        if st is None:
            state_text = "没有活动任务"
        else:
            state_text = f"任务 {st.task_id} {st.status.value}"
        if ident is not None:
            store = SessionStore(sdir)
            with store.locked(ident.session_key):
                sess = store.load_session(ident, create=True)
                turn = int(sess.get("turn_index") or 0)
            emit_context(
                f"LongRun：{state_text} / 当前会话只读（turn {turn}，"
                f"session {ident.session_id}）。写操作会先被拒绝并给出待批准请求："
                "发送 /yes 批准本轮；也可 /yes --path <项目内路径> 预授权或 /longrun-flash。",
                event="SessionStart",
            )
        else:
            emit_context(
                f"LongRun：{state_text} / 无法识别当前会话，"
                "写操作将按 fail-closed 拒绝。",
                event="SessionStart",
            )
    except Exception:  # noqa: BLE001
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    _utf8()
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    event = str(payload.get("hook_event_name") or "")
    if event == "PreToolUse":
        return handle_pre_tool_use(payload)
    if event == "PostToolUse":
        return handle_post_tool_use(payload)
    if event == "UserPromptSubmit":
        return handle_user_prompt(payload)
    if event == "SessionStart":
        return handle_session_start(payload)
    if event == "Stop":
        return handle_stop(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
