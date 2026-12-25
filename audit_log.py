"""双向留痕：记录跨项目授权和写入。

两处日志，缺一不可：

    目标项目/<root>/.longrun/audit.jsonl     谁从这里授权、谁写了什么
    全局 ~/.local/share/longrun/audit.jsonl  本会话对所有项目的动作

为什么两边都写：目标项目换了机器/换了 Agent，仍能查到"这个文件是谁改的"；
全局日志让发起方在会话结束后复盘"我这轮碰了哪些项目"。

格式：每行一个 JSON 对象，追加写，不重写。字段：

    ts         ISO 8601 本地时间
    actor      发起方项目根（跨项目授权时 != target）
    target     被授权的项目根
    action     yes / no / flash / off / init / write / deny
    reason     授权原因或拒绝理由
    tool       写操作对应的工具名（仅 write/deny）
    paths      涉及的文件（仅 write/deny，尽力提取）
    turn       授权时的租约轮次
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

GLOBAL_LOG = Path.home() / ".local" / "share" / "longrun" / "audit.jsonl"
MAX_LINE_BYTES = 4000


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _write(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False)
    if len(line.encode("utf-8")) > MAX_LINE_BYTES:
        record = {**record, "paths": (record.get("paths") or [])[:20], "truncated": True}
        line = json.dumps(record, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except (OSError, AttributeError):
            pass


def record(
    *,
    target: Path,
    actor: Path | None = None,
    action: str,
    reason: str = "",
    tool: str = "",
    paths: list[str] | None = None,
    turn: int | None = None,
    global_only: bool = False,
    state_dir: Path | None = None,
    profile: str | None = None,
    session_id: str | None = None,
    turn_id: int | None = None,
    lease_id: str | None = None,
    target_realpath: str | None = None,
    op: str | None = None,
    before_hash: str | None = None,
    after_hash: str | None = None,
    scope: str | None = None,
    highlight: bool = False,
    allowed_paths: list[str] | None = None,
    allowed_ops: list[str] | None = None,
    pending_id: str | None = None,
    pending_tool: str | None = None,
    pending_target: str | None = None,
    approval_source: str | None = None,
) -> None:
    """写一条审计记录。调用方不应让它抛异常影响主流程。

    state_dir 指定项目内的审计目录（`<root>/.longrun` 或
    `<root>/.longrun/<profile>`）；不传时退回 `<root>/.longrun`，
    兼容旧调用。profile 会写进记录，便于跨 CLI 区分。
    """
    actor_path = (actor or target).resolve()
    target_path = target.resolve()
    entry: dict[str, Any] = {
        "ts": _now(),
        "actor": str(actor_path),
        "target": str(target_path),
        "action": action,
    }
    if reason:
        entry["reason"] = reason
    if tool:
        entry["tool"] = tool
    if paths:
        entry["paths"] = list(paths)
    if turn is not None:
        entry["turn"] = turn
    if profile:
        entry["profile"] = profile
    if session_id:
        entry["session_id"] = session_id
    if turn_id is not None:
        entry["turn_id"] = turn_id
    if lease_id:
        entry["lease_id"] = lease_id
    if target_realpath:
        entry["target_realpath"] = target_realpath
    if op:
        entry["op"] = op
    if before_hash is not None:
        entry["before_hash"] = before_hash
    if after_hash is not None:
        entry["after_hash"] = after_hash
    if scope:
        entry["scope"] = scope
    if highlight:
        entry["highlight"] = True
    if allowed_paths:
        entry["allowed_paths"] = list(allowed_paths)
    if allowed_ops:
        entry["allowed_ops"] = list(allowed_ops)
    if pending_id:
        entry["pending_id"] = pending_id
    if pending_tool:
        entry["pending_tool"] = pending_tool
    if pending_target:
        entry["pending_target"] = pending_target
    if approval_source:
        entry["approval_source"] = approval_source

    try:
        _write(GLOBAL_LOG, entry)
    except OSError:
        pass
    if not global_only:
        try:
            _write((state_dir or (target_path / ".longrun")) / "audit.jsonl", entry)
        except OSError:
            pass


def recent(target: Path, limit: int = 20) -> list[dict[str, Any]]:
    """读取目标项目最近的审计记录（用于状态展示）。"""
    path = target / ".longrun" / "audit.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def find_last_write(
    state_dir: Path,
    *,
    session_id: str | None = None,
    target_realpath: str | None = None,
    tool: str | None = None,
    limit: int = 400,
) -> dict[str, Any] | None:
    """在项目审计日志里找最近一条匹配的 allow 写记录（用于补 after_hash）。"""
    path = state_dir / "audit.jsonl"
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines[-limit:]):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("action") != "write":
            continue
        if session_id is not None and entry.get("session_id") != session_id:
            continue
        if target_realpath is not None and entry.get("target_realpath") != target_realpath:
            continue
        if tool is not None and entry.get("tool") != tool:
            continue
        return entry
    return None


def extract_paths(tool: str, tool_input: dict[str, Any]) -> list[str]:
    """从工具输入里提取可能被改动的路径，用于留痕与展示。"""
    if tool == "Bash":
        cmd = str(tool_input.get("command") or "")
        return [f"<shell> {cmd[:200]}"] if cmd else []
    for key in ("file_path", "notebook_path", "path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return [value.strip()]
    return []