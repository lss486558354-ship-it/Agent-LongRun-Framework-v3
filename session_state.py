"""会话级写租约与状态存储。

分层：
    项目级 canonical state   <state_dir>/state.json（任务/checkpoint/commit_seq，
                             由 StateStore 的跨进程锁 + revision CAS 管理）
    会话级 state             <state_dir>/sessions/<session_key>.json
                             （turn_index / active_lease / flash）
    跨会话显式租约           <state_dir>/project_leases.json
                             （必须显式 --scope project --ttl 才会写入）
    自动会话标识             <state_dir>/sessions/_auto/<host_key>.json

租约结构（权限只认这些字段，reason 只进审计）：
    lease_id / project_id / session_id / turn_id / task_epoch / task_id /
    reason / allowed_paths / allowed_ops / expires_at / consumed

会话标识解析顺序：
    1. payload.session_id
    2. payload.transcript_path 规范化路径的 SHA-256
    3. 环境变量 LONGRUN_SESSION_ID
    4. 按宿主进程祖先显式生成 UUID 并持久化（同一宿主进程内固定）
    都拿不到时返回 None，由门禁 fail-closed 拒绝写入。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import danger_ops
from state_machine import _state_file_lock, now_iso

SESSION_SCHEMA_VERSION = 1
LEASE_SCHEMA_VERSION = 1
PENDING_SCHEMA_VERSION = 1
DEFAULT_SESSION_TTL_SECONDS = 60 * 60
DEFAULT_PENDING_TTL_SECONDS = 10 * 60
MAX_TTL_SECONDS = 480 * 60  # 8 小时
DEFAULT_LOCK_TIMEOUT = 10.0

VALID_OPS = ("write_file", "bash")
DEFAULT_OPS = ("write_file",)

_PROFILE_SKIP_ANCESTORS = frozenset(
    {
        "python",
        "python.exe",
        "pythonw.exe",
        "python3",
        "python3.exe",
        "cmd",
        "cmd.exe",
        "bash",
        "bash.exe",
        "sh",
        "sh.exe",
        "dash",
        "zsh",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "conhost.exe",
    }
)


@dataclass(frozen=True)
class SessionIdentity:
    session_id: str
    session_key: str
    source: str


# ---------------------------------------------------------------------------
# 路径与标识
# ---------------------------------------------------------------------------


def canonical_path(path: str | os.PathLike[str], root: Path | None = None) -> str:
    """realpath 规范化（解析 symlink / ..）。相对路径按 root 解析。"""
    raw = str(path)
    if not os.path.isabs(raw) and root is not None:
        raw = os.path.join(str(root), raw)
    return os.path.realpath(os.path.abspath(raw))


def path_key(path: str) -> str:
    """用于比较的规范化键（Windows 下统一小写与分隔符）。"""
    return os.path.normcase(path)


def is_within_path(child_key: str, parent_key: str) -> bool:
    """child_key 是否等于或位于 parent_key 之内（两者都须先过 path_key）。"""
    if child_key == parent_key:
        return True
    parent = parent_key.rstrip("\\/")
    if not parent:
        return child_key.startswith(parent_key)
    return child_key.startswith(parent + os.sep)


def project_id_for(root: Path) -> str:
    return hashlib.sha256(path_key(canonical_path(root)).encode("utf-8")).hexdigest()[:16]


def session_key_for(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]


def _identity(session_id: str, source: str) -> SessionIdentity:
    return SessionIdentity(
        session_id=session_id,
        session_key=session_key_for(session_id),
        source=source,
    )


# ---------------------------------------------------------------------------
# 进程祖先（无 session_id 时的兜底会话标识）
# ---------------------------------------------------------------------------


def _windows_process_table() -> dict[int, tuple[int, str]]:
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:  # noqa: BLE001
        return {}

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snapshot in (0, -1, None):
        return {}
    table: dict[int, tuple[int, str]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            table[int(entry.th32ProcessID)] = (
                int(entry.th32ParentProcessID),
                str(entry.szExeFile),
            )
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return table


def _posix_process_table() -> dict[int, tuple[int, str]]:
    table: dict[int, tuple[int, str]] = {}
    proc = Path("/proc")
    if not proc.is_dir():
        return table
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat.rfind(")")
            if rparen <= 0:
                continue
            comm = stat[stat.find("(") + 1 : rparen]
            fields = stat[rparen + 2 :].split()
            table[int(entry.name)] = (int(fields[1]), comm)
        except (OSError, ValueError, IndexError):
            continue
    return table


def _ancestor_chain() -> list[tuple[int, str]]:
    table = _windows_process_table() if os.name == "nt" else _posix_process_table()
    chain: list[tuple[int, str]] = []
    cursor = os.getpid()
    seen = {cursor}
    for _ in range(16):
        entry = table.get(cursor)
        if entry is None:
            break
        ppid, _ = entry
        if ppid <= 0 or ppid in seen:
            break
        parent = table.get(ppid)
        pname = parent[1] if parent else ""
        chain.append((ppid, pname))
        seen.add(ppid)
        cursor = ppid
    return chain


def _fallback_host_key() -> str | None:
    chain = _ancestor_chain()
    for pid, name in chain:
        lname = (name or "").lower()
        if "claude" in lname or "codex" in lname:
            return f"{lname}:{pid}"
    for pid, name in chain:
        lname = (name or "").lower()
        if lname and lname not in _PROFILE_SKIP_ANCESTORS:
            return f"{lname}:{pid}"
    if chain:
        pid, name = chain[-1]
        return f"{(name or 'proc').lower()}:{pid}"
    return None


def resolve_session_identity(
    payload: dict[str, Any] | None,
    state_dir: Path | None = None,
) -> SessionIdentity | None:
    """从 hook payload 解析会话标识；fail-closed 时返回 None。"""
    payload = payload or {}

    raw_sid = payload.get("session_id")
    if isinstance(raw_sid, str) and raw_sid.strip():
        return _identity(raw_sid.strip(), "payload.session_id")

    transcript = payload.get("transcript_path")
    if isinstance(transcript, str) and transcript.strip():
        norm = path_key(canonical_path(transcript.strip()))
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]
        return _identity(f"transcript:{digest}", "transcript_path")

    env_sid = (os.environ.get("LONGRUN_SESSION_ID") or "").strip()
    if env_sid:
        return _identity(env_sid, "env:LONGRUN_SESSION_ID")

    host = _fallback_host_key()
    if not host or state_dir is None:
        return None

    auto_dir = Path(state_dir) / "sessions" / "_auto"
    auto_dir.mkdir(parents=True, exist_ok=True)
    host_key = hashlib.sha256(host.encode("utf-8")).hexdigest()[:32]
    marker = auto_dir / f"{host_key}.json"
    lock = auto_dir / f"{host_key}.lock"
    with _state_file_lock(lock, DEFAULT_LOCK_TIMEOUT):
        sid = ""
        if marker.is_file():
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    sid = str(data.get("session_id") or "").strip()
            except (OSError, ValueError):
                sid = ""
        if not sid:
            sid = "auto:" + uuid.uuid4().hex
            marker.write_text(
                json.dumps(
                    {
                        "session_id": sid,
                        "host_key": host,
                        "created_at": now_iso(),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
    return _identity(sid, "generated_process_host")


# ---------------------------------------------------------------------------
# 会话 / 项目租约存储
# ---------------------------------------------------------------------------


class SessionStateConflict(RuntimeError):
    """项目级租约文件 CAS 冲突。"""


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{uuid.uuid4().hex}.json.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class SessionStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.sessions_dir = self.state_dir / "sessions"
        self.project_leases_path = self.state_dir / "project_leases.json"
        self.project_leases_lock_path = self.state_dir / "project_leases.lock"

    # -- 会话级 -------------------------------------------------------------

    def session_path(self, session_key: str) -> Path:
        return self.sessions_dir / f"{session_key}.json"

    def session_lock_path(self, session_key: str) -> Path:
        return self.sessions_dir / f"{session_key}.lock"

    @contextmanager
    def locked(self, session_key: str) -> Iterator[None]:
        with _state_file_lock(self.session_lock_path(session_key), DEFAULT_LOCK_TIMEOUT):
            yield

    @staticmethod
    def default_session(ident: SessionIdentity) -> dict[str, Any]:
        return {
            "schema_version": SESSION_SCHEMA_VERSION,
            "session_id": ident.session_id,
            "session_key": ident.session_key,
            "turn_index": 0,
            "access_mode": "read_only",
            "active_lease": None,
            "pending_request": None,
            "flash": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }

    def load_session(self, ident: SessionIdentity, *, create: bool = False) -> dict[str, Any]:
        path = self.session_path(ident.session_key)
        if not path.is_file():
            data = self.default_session(ident)
            if create:
                self.save_session(data)
            return data
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self.default_session(ident)
        if not isinstance(data, dict):
            return self.default_session(ident)
        data.setdefault("schema_version", SESSION_SCHEMA_VERSION)
        data.setdefault("session_id", ident.session_id)
        data.setdefault("session_key", ident.session_key)
        data.setdefault("turn_index", 0)
        data.setdefault("access_mode", "read_only")
        data.setdefault("active_lease", None)
        data.setdefault("pending_request", None)
        data.setdefault("flash", None)
        return data

    def save_session(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_iso()
        _atomic_write_json(self.session_path(str(data["session_key"])), data)

    # -- 项目级显式租约 -----------------------------------------------------

    @contextmanager
    def project_locked(self) -> Iterator[None]:
        with _state_file_lock(self.project_leases_lock_path, DEFAULT_LOCK_TIMEOUT):
            yield

    def load_project_leases(self) -> dict[str, Any]:
        if not self.project_leases_path.is_file():
            return {"schema_version": LEASE_SCHEMA_VERSION, "revision": 0, "leases": []}
        try:
            data = json.loads(self.project_leases_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"schema_version": LEASE_SCHEMA_VERSION, "revision": 0, "leases": []}
        if not isinstance(data, dict):
            return {"schema_version": LEASE_SCHEMA_VERSION, "revision": 0, "leases": []}
        if not isinstance(data.get("leases"), list):
            data["leases"] = []
        data.setdefault("revision", 0)
        return data

    def save_project_leases(
        self,
        data: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> int:
        if expected_revision is not None:
            current = int(self.load_project_leases().get("revision") or 0)
            if current != int(expected_revision):
                raise SessionStateConflict(
                    f"project_leases revision 冲突：期望 {expected_revision}，当前 {current}"
                )
        revision = int(data.get("revision") or 0) + 1
        data["revision"] = revision
        _atomic_write_json(self.project_leases_path, data)
        return revision


# ---------------------------------------------------------------------------
# 租约
# ---------------------------------------------------------------------------


def make_lease(
    *,
    root: Path,
    ident: SessionIdentity,
    turn_id: int,
    task_id: str,
    task_epoch: str | None,
    reason: str,
    allowed_paths: list[str],
    allowed_ops: list[str],
    scope: str,
    ttl_seconds: int,
) -> dict[str, Any]:
    now = time.time()
    expires = now + max(1, int(ttl_seconds))
    return {
        "schema_version": LEASE_SCHEMA_VERSION,
        "lease_id": uuid.uuid4().hex,
        "project_id": project_id_for(root),
        "session_id": ident.session_id,
        "turn_id": int(turn_id),
        "task_epoch": task_epoch,
        "task_id": task_id,
        "reason": reason,
        "allowed_paths": list(allowed_paths),
        "allowed_ops": list(allowed_ops),
        "scope": scope,
        "issued_at": now_iso(),
        "expires_at": float(expires),
        "expires_at_iso": datetime.fromtimestamp(expires, tz=timezone.utc).isoformat(
            timespec="seconds"
        ),
        "consumed": False,
        "consumed_at": None,
        "consumed_reason": None,
    }


def consume_lease(lease: dict[str, Any] | None, reason: str) -> dict[str, Any] | None:
    if isinstance(lease, dict) and not lease.get("consumed"):
        lease["consumed"] = True
        lease["consumed_at"] = now_iso()
        lease["consumed_reason"] = reason
    return lease


def lease_time_valid(lease: dict[str, Any] | None, now: float | None = None) -> tuple[bool, str]:
    if not isinstance(lease, dict):
        return False, "没有活动租约"
    if lease.get("consumed"):
        return False, "租约已消费"
    try:
        expires = float(lease.get("expires_at"))
    except (TypeError, ValueError):
        return False, "租约缺少有效 expires_at"
    if expires <= (now if now is not None else time.time()):
        return False, "租约已过期"
    return True, ""


def make_pending_request(
    *,
    root: Path,
    ident: SessionIdentity,
    turn_id: int,
    task_id: str,
    task_epoch: str | None,
    tool: str,
    op: str,
    allowed_paths: list[str],
    allowed_ops: list[str],
    target_realpath: str | None = None,
    command: str = "",
    reason: str = "",
    ttl_seconds: int = DEFAULT_PENDING_TTL_SECONDS,
) -> dict[str, Any]:
    """Build one pending human approval derived from a denied tool call.

    The pending object is only a proposal; approval must still come from a
    real user message (/yes) and is validated against session/turn/task.
    """
    now = time.time()
    expires = now + max(1, int(ttl_seconds))
    return {
        "schema_version": PENDING_SCHEMA_VERSION,
        "pending_id": uuid.uuid4().hex,
        "project_id": project_id_for(root),
        "session_id": ident.session_id,
        "turn_id": int(turn_id),
        "task_epoch": task_epoch,
        "task_id": task_id,
        "tool": tool,
        "op": op,
        "target_realpath": target_realpath,
        "allowed_paths": list(allowed_paths),
        "allowed_ops": list(allowed_ops),
        "command": str(command or "")[:400],
        "reason": str(reason or "")[:300],
        "created_at": now_iso(),
        "expires_at": float(expires),
        "expires_at_iso": datetime.fromtimestamp(expires, tz=timezone.utc).isoformat(
            timespec="seconds"
        ),
        "consumed": False,
        "consumed_at": None,
        "consumed_reason": None,
    }


def consume_pending(pending: dict[str, Any] | None, reason: str) -> dict[str, Any] | None:
    if isinstance(pending, dict) and not pending.get("consumed"):
        pending["consumed"] = True
        pending["consumed_at"] = now_iso()
        pending["consumed_reason"] = reason
    return pending


def pending_time_valid(
    pending: dict[str, Any] | None,
    now: float | None = None,
) -> tuple[bool, str]:
    if not isinstance(pending, dict):
        return False, "没有待批准请求"
    if pending.get("consumed"):
        return False, "待批准请求已处理"
    try:
        expires = float(pending.get("expires_at"))
    except (TypeError, ValueError):
        return False, "待批准请求缺少有效 expires_at"
    if expires <= (now if now is not None else time.time()):
        return False, "待批准请求已过期"
    return True, ""


def active_pending(
    session_state: dict[str, Any] | None,
    ident: SessionIdentity,
    *,
    task_id: str | None = None,
    task_epoch: str | None = None,
    root: Path | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Return the session's currently approvable pending request and why not."""
    pending = (session_state or {}).get("pending_request")
    if not isinstance(pending, dict):
        return None, "当前会话没有待批准请求"
    ok, why = pending_time_valid(pending, now)
    if not ok:
        return None, why
    if pending.get("session_id") != ident.session_id:
        return None, "待批准请求不属于当前会话"
    if root is not None and pending.get("project_id") != project_id_for(root):
        return None, "待批准请求 project_id 与当前项目不匹配"
    try:
        pending_turn = int(pending.get("turn_id"))
    except (TypeError, ValueError):
        return None, "待批准请求缺少 turn_id"
    try:
        current_turn = int((session_state or {}).get("turn_index") or 0)
    except (TypeError, ValueError):
        current_turn = 0
    if pending_turn != current_turn:
        return (
            None,
            f"待批准请求 turn_id={pending_turn} 与当前会话 turn_index={current_turn} 不匹配",
        )
    if task_id is not None and pending.get("task_id") != task_id:
        return None, "待批准请求 task_id 与当前任务不匹配"
    if task_epoch is not None and pending.get("task_epoch") != task_epoch:
        return None, "待批准请求 task_epoch 与当前任务不匹配"
    return pending, ""


def session_lease_for(
    session_state: dict[str, Any] | None,
    ident: SessionIdentity,
    *,
    task_id: str | None = None,
    task_epoch: str | None = None,
    root: Path | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """返回当前会话的有效租约，或 (None, 失效原因)。"""
    lease = (session_state or {}).get("active_lease")
    if not isinstance(lease, dict):
        return None, "当前会话没有活动租约"
    ok, why = lease_time_valid(lease, now)
    if not ok:
        return None, why
    if lease.get("session_id") != ident.session_id:
        return None, "租约不属于当前会话"
    if root is not None and lease.get("project_id") != project_id_for(root):
        return None, "租约 project_id 与当前项目不匹配"
    try:
        lease_turn = int(lease.get("turn_id"))
    except (TypeError, ValueError):
        return None, "租约缺少 turn_id"
    try:
        current_turn = int((session_state or {}).get("turn_index") or 0)
    except (TypeError, ValueError):
        current_turn = 0
    if lease_turn != current_turn:
        return None, f"租约 turn_id={lease_turn} 与当前会话 turn_index={current_turn} 不匹配"
    if task_id is not None and lease.get("task_id") != task_id:
        return None, "租约 task_id 与当前任务不匹配"
    if task_epoch is not None and lease.get("task_epoch") != task_epoch:
        return None, "租约 task_epoch 与当前任务不匹配"
    return lease, ""


def active_project_leases(
    store: SessionStore,
    root: Path,
    *,
    task_id: str,
    task_epoch: str | None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    data = store.load_project_leases()
    pid = project_id_for(root)
    out: list[dict[str, Any]] = []
    for lease in data.get("leases") or []:
        if not isinstance(lease, dict):
            continue
        if lease.get("scope") != "project":
            continue
        ok, _ = lease_time_valid(lease, now)
        if not ok:
            continue
        if lease.get("project_id") != pid:
            continue
        if lease.get("task_id") != task_id:
            continue
        if lease.get("task_epoch") != task_epoch:
            continue
        out.append(lease)
    return out


def active_flash(
    session_state: dict[str, Any] | None,
    now: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    flash = (session_state or {}).get("flash")
    if not isinstance(flash, dict):
        return None, "未开启 flash"
    if flash.get("consumed"):
        return None, "flash 已关闭"
    try:
        expires = float(flash.get("expires_at"))
    except (TypeError, ValueError):
        return None, "flash 缺少有效期"
    if expires <= (now if now is not None else time.time()):
        return None, "flash 已过期"
    return flash, ""


def grant_deny_reason(
    grant: dict[str, Any],
    *,
    op: str,
    target_path: str | None,
    root: Path,
    bash_command: str = "",
    is_flash: bool = False,
) -> str | None:
    """检查 grant 的 allowed_ops / allowed_paths；None 表示通过。"""
    allowed_ops = [str(item) for item in (grant.get("allowed_ops") or [])]
    if op not in allowed_ops:
        return f"操作 {op} 未在 allowed_ops 中（允许：{', '.join(allowed_ops) or '无'}）"

    allowed_paths = [
        path_key(canonical_path(str(item), root))
        for item in (grant.get("allowed_paths") or [])
    ]
    root_key = path_key(canonical_path(root))

    if op == "bash":
        if root_key not in allowed_paths:
            return "Bash 不受路径约束；授权 Bash 需要 allowed_paths 包含项目根（--path .）"
        if is_flash:
            hit = danger_ops.detect(str(bash_command or ""))
            if hit is not None:
                return f"flash 模式不放行危险操作（{hit}）"
        return None

    if not target_path:
        return "缺少目标路径"
    target_key = path_key(canonical_path(target_path, root))
    if not is_within_path(target_key, root_key):
        return "目标路径在项目根之外"
    if not any(is_within_path(target_key, allowed) for allowed in allowed_paths):
        return "目标路径不在 allowed_paths 内"
    return None
