"""会话级写租约：session_id + turn_id + allowed_paths/ops + 过期/消费。"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

import longrun_hook
import session_state
from memory_client import InMemoryBackend
from state_machine import StateConflict, StateStore
from workflow_manager import LongRunAgent

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LONGRUN_PROFILE", "claude")
    root = tmp_path / "proj"
    root.mkdir()
    agent = LongRunAgent(
        InMemoryBackend(), root=root, profile="claude", strict_memory=False
    )
    agent.start_task("session lease tests")
    return root


def _context(capsys) -> str:
    out = capsys.readouterr().out.strip()
    if not out:
        return ""
    parts: list[str] = []
    for line in out.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            parts.append(line)
            continue
        hso = data.get("hookSpecificOutput") or {}
        text = hso.get("additionalContext") or hso.get("permissionDecisionReason") or ""
        if text:
            parts.append(str(text))
    return "\n".join(parts)


def _send(root: Path, prompt: str, session_id: str, capsys) -> str:
    longrun_hook.handle_user_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(root),
            "prompt": prompt,
            "session_id": session_id,
        }
    )
    return _context(capsys)


def _pre(root: Path, tool: str, tool_input: dict, session_id: str, capsys) -> str:
    longrun_hook.handle_pre_tool_use(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "cwd": str(root),
            "session_id": session_id,
            "tool_input": tool_input,
        }
    )
    out = capsys.readouterr().out.strip()
    if not out:
        return "allow"
    try:
        data = json.loads(out.splitlines()[-1])
    except ValueError:
        return "invalid:" + out
    hso = data.get("hookSpecificOutput") or {}
    return str(hso.get("permissionDecision") or "allow")


def _write(root: Path, rel: str, session_id: str, capsys) -> str:
    return _pre(root, "Write", {"file_path": str(root / rel)}, session_id, capsys)


def _audit_entries(root: Path) -> list[dict]:
    path = root / ".longrun" / "claude" / "audit.jsonl"
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------------------
# A. A /yes，B 尝试写 → B deny
# ---------------------------------------------------------------------------


def test_other_session_cannot_use_a_lease(project, capsys):
    _send(project, "/yes --path mod.jar", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-B", capsys) == "deny"
    assert _write(project, "mod.jar", "sess-A", capsys) == "allow"


# ---------------------------------------------------------------------------
# B. A /yes，B 发普通消息 → A 仍有效；A 自己的普通消息才失效
# ---------------------------------------------------------------------------


def test_session_b_message_does_not_revoke_a_lease(project, capsys):
    _send(project, "/yes --path mod.jar", "sess-A", capsys)
    _send(project, "普通消息", "sess-B", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "allow"

    _send(project, "A 的下一条普通消息", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "deny"


def test_each_session_has_its_own_turn_index(project, capsys):
    _send(project, "/yes --path mod.jar", "sess-A", capsys)
    _send(project, "B 普通消息", "sess-B", capsys)
    store = session_state.SessionStore(project / ".longrun" / "claude")
    a = store.load_session(session_state.SessionIdentity("sess-A", session_state.session_key_for("sess-A"), "test"))
    b = store.load_session(session_state.SessionIdentity("sess-B", session_state.session_key_for("sess-B"), "test"))
    assert a["turn_index"] == 1
    assert b["turn_index"] == 1  # B 从 0 推进到 1，没有碰 A 的轮次


# ---------------------------------------------------------------------------
# C. allowed_paths 只含 jar 时写 handoff.txt → deny
# ---------------------------------------------------------------------------


def test_path_outside_allowed_paths_denied(project, capsys):
    _send(project, "/yes --path mod.jar", "sess-A", capsys)
    assert _write(project, "handoff.txt", "sess-A", capsys) == "deny"
    assert _write(project, "mod.jar", "sess-A", capsys) == "allow"


def test_allowed_directory_covers_children(project, capsys):
    (project / "sub").mkdir()
    _send(project, "/yes --path sub", "sess-A", capsys)
    assert _write(project, "sub/ok.txt", "sess-A", capsys) == "allow"
    assert _write(project, "other.txt", "sess-A", capsys) == "deny"


def test_yes_requires_declared_path(project, capsys):
    text = _send(project, "/yes 只写原因", "sess-A", capsys)
    assert "--path" in text
    assert _write(project, "mod.jar", "sess-A", capsys) == "deny"


# ---------------------------------------------------------------------------
# D. ../ 与 symlink 逃逸 allowed_paths → deny
# ---------------------------------------------------------------------------


def test_dotdot_escape_denied(project, capsys):
    (project / "allowed").mkdir()
    _send(project, "/yes --path allowed", "sess-A", capsys)
    target = str(project / "allowed" / ".." / "handoff.txt")
    assert _pre(project, "Write", {"file_path": target}, "sess-A", capsys) == "deny"
    assert _write(project, "allowed/ok.txt", "sess-A", capsys) == "allow"


def test_symlink_escape_denied(project, tmp_path, capsys):
    import os
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "allowed").mkdir()
    link = project / "allowed" / "link"
    created = False
    try:
        link.symlink_to(outside, target_is_directory=True)
        created = True
    except (OSError, NotImplementedError, AttributeError):
        if os.name == "nt":
            # 无符号链接权限时退而用 junction（同样会被 realpath 解析）。
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                capture_output=True,
                text=True,
            )
            created = proc.returncode == 0 and link.exists()
    if not created:
        pytest.skip("当前环境不允许创建 symlink/junction")
    try:
        _send(project, "/yes --path allowed", "sess-A", capsys)
        assert _pre(project, "Write", {"file_path": str(link / "x.txt")}, "sess-A", capsys) == "deny"
        assert _write(project, "allowed/ok.txt", "sess-A", capsys) == "allow"
    finally:
        if link.exists():
            link.rmdir()


# ---------------------------------------------------------------------------
# E. 两个会话同时写 canonical state → CAS 冲突，只有一个成功
# ---------------------------------------------------------------------------


def test_concurrent_canonical_writes_cas_one_wins(project):
    store_a = StateStore(project, profile="claude")
    store_b = StateStore(project, profile="claude")
    state_a = store_a.load()
    state_b = store_b.load()
    assert state_a is not None and state_b is not None
    rev = state_a.revision
    state_a.next_step = "from A"
    state_a.decisions.append("A")
    store_a.save(
        state_a,
        expected_revision=rev,
        expected_task_id=state_a.task_id,
        expected_task_epoch=state_a.task_epoch,
    )
    state_b.next_step = "from B"
    state_b.decisions.append("B")
    with pytest.raises(StateConflict):
        store_b.save(
            state_b,
            expected_revision=rev,
            expected_task_id=state_b.task_id,
            expected_task_epoch=state_b.task_epoch,
        )
    final = store_a.load()
    assert final is not None
    assert final.next_step == "from A"
    assert "B" not in final.decisions


def test_threaded_canonical_writes_only_one_commits(project):
    barrier = threading.Barrier(2)
    results: list[str] = []

    def worker(tag: str) -> None:
        store = StateStore(project, profile="claude")
        state = store.load()
        assert state is not None
        barrier.wait(timeout=5)
        state.next_step = f"from {tag}"
        try:
            store.save(
                state,
                expected_revision=state.revision,
                expected_task_id=state.task_id,
                expected_task_epoch=state.task_epoch,
            )
            results.append(f"ok:{tag}")
        except StateConflict:
            results.append(f"conflict:{tag}")

    threads = [threading.Thread(target=worker, args=(tag,)) for tag in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sum(r.startswith("ok:") for r in results) == 1
    assert sum(r.startswith("conflict:") for r in results) == 1


# ---------------------------------------------------------------------------
# F. 两个会话各自 /yes → 各自租约独立，互不覆盖
# ---------------------------------------------------------------------------


def test_two_sessions_each_yes_are_independent(project, capsys):
    _send(project, "/yes --path a.txt", "sess-A", capsys)
    _send(project, "/yes --path b.txt", "sess-B", capsys)
    assert _write(project, "a.txt", "sess-A", capsys) == "allow"
    assert _write(project, "b.txt", "sess-B", capsys) == "allow"
    assert _write(project, "b.txt", "sess-A", capsys) == "deny"
    assert _write(project, "a.txt", "sess-B", capsys) == "deny"

    # A 的新 /yes 只替换 A 自己，不影响 B
    _send(project, "/yes --path a.txt", "sess-A", capsys)
    assert _write(project, "b.txt", "sess-B", capsys) == "allow"


# ---------------------------------------------------------------------------
# 会话标识解析
# ---------------------------------------------------------------------------


def test_session_identity_prefers_payload_session_id():
    ident = session_state.resolve_session_identity(
        {"session_id": "abc", "transcript_path": "C:/x/y.jsonl"}
    )
    assert ident is not None
    assert ident.session_id == "abc"
    assert ident.source == "payload.session_id"


def test_session_identity_transcript_path_is_stable(tmp_path):
    path = str(tmp_path / "transcript.jsonl")
    a = session_state.resolve_session_identity({"transcript_path": path})
    b = session_state.resolve_session_identity({"transcript_path": path})
    c = session_state.resolve_session_identity({"transcript_path": str(tmp_path / "other.jsonl")})
    assert a is not None and b is not None and c is not None
    assert a.session_id == b.session_id
    assert a.source == "transcript_path"
    assert a.session_id != c.session_id


def test_session_identity_env_override(monkeypatch):
    monkeypatch.setenv("LONGRUN_SESSION_ID", "env-sess")
    ident = session_state.resolve_session_identity({})
    assert ident is not None and ident.session_id == "env-sess"


def test_session_identity_generated_is_pinned_per_host(tmp_path, monkeypatch):
    monkeypatch.delenv("LONGRUN_SESSION_ID", raising=False)
    monkeypatch.setattr(session_state, "_fallback_host_key", lambda: "claude:1234")
    sdir = tmp_path / ".longrun" / "claude"
    first = session_state.resolve_session_identity({}, sdir)
    second = session_state.resolve_session_identity({}, sdir)
    assert first is not None and second is not None
    assert first.session_id == second.session_id
    assert first.source == "generated_process_host"

    monkeypatch.setattr(session_state, "_fallback_host_key", lambda: "claude:5678")
    other = session_state.resolve_session_identity({}, sdir)
    assert other is not None and other.session_id != first.session_id


def test_missing_session_identity_fails_closed(project, monkeypatch, capsys):
    monkeypatch.delenv("LONGRUN_SESSION_ID", raising=False)
    monkeypatch.setattr(session_state, "_fallback_host_key", lambda: None)
    longrun_hook.handle_pre_tool_use(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "cwd": str(project),
            "tool_input": {"file_path": str(project / "mod.jar")},
        }
    )
    out = capsys.readouterr().out
    assert '"permissionDecision": "deny"' in out
    assert "fail-closed" in out


# ---------------------------------------------------------------------------
# scope / ttl / no / bash / flash / audit / post
# ---------------------------------------------------------------------------


def test_project_scope_requires_ttl_and_shares_across_sessions(project, capsys):
    text = _send(project, "/yes --scope project --path shared.txt", "sess-A", capsys)
    assert "--ttl" in text
    assert _write(project, "shared.txt", "sess-B", capsys) == "deny"

    text = _send(
        project, "/yes --scope project --ttl 30m --path shared.txt", "sess-A", capsys
    )
    assert "项目级租约" in text
    assert _write(project, "shared.txt", "sess-B", capsys) == "allow"
    assert _write(project, "other.txt", "sess-B", capsys) == "deny"

    # 过期后拒绝
    store = session_state.SessionStore(project / ".longrun" / "claude")
    with store.project_locked():
        data = store.load_project_leases()
        for lease in data["leases"]:
            lease["expires_at"] = time.time() - 1
        store.save_project_leases(data, expected_revision=int(data["revision"]))
    assert _write(project, "shared.txt", "sess-B", capsys) == "deny"


def test_no_revokes_current_session_lease(project, capsys):
    _send(project, "/yes --path mod.jar", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "allow"
    _send(project, "/no", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "deny"


def test_bash_requires_root_path_and_bash_op(project, capsys):
    text = _send(project, "/yes --path mod.jar --op bash", "sess-A", capsys)
    assert "--path ." in text
    assert _pre(project, "Bash", {"command": "echo hi"}, "sess-A", capsys) == "deny"

    _send(project, "/yes --path . --op write_file", "sess-A", capsys)
    assert _pre(project, "Bash", {"command": "echo hi"}, "sess-A", capsys) == "deny"

    _send(project, "/yes --path . --op write_file --op bash", "sess-A", capsys)
    assert _pre(project, "Bash", {"command": "echo hi"}, "sess-A", capsys) == "allow"


def test_flash_is_session_scoped_and_path_scoped(project, capsys):
    _send(project, "/longrun-flash 5 --path mod.jar", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "allow"
    assert _write(project, "other.txt", "sess-A", capsys) == "deny"
    # session B 不受 A 的 flash 影响
    assert _write(project, "mod.jar", "sess-B", capsys) == "deny"
    # A 的普通消息不撤销 flash
    _send(project, "继续", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "allow"
    _send(project, "/longrun-off", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "deny"


def test_flash_default_blocks_dangerous_bash(project, capsys):
    _send(project, "/longrun-flash 5", "sess-A", capsys)
    assert _pre(project, "Bash", {"command": "echo hi"}, "sess-A", capsys) == "allow"
    assert _pre(project, "Bash", {"command": "git push origin main"}, "sess-A", capsys) == "deny"


def test_main_dispatches_stdin_events(project, monkeypatch, capsys):
    import io

    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "cwd": str(project),
        "session_id": "sess-main",
        "tool_input": {"file_path": str(project / "mod.jar")},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    longrun_hook.main([])
    out = capsys.readouterr().out
    assert '"permissionDecision": "deny"' in out

    prompt = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": str(project),
        "session_id": "sess-main",
        "prompt": "/yes --path mod.jar",
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(prompt)))
    longrun_hook.main([])
    out = capsys.readouterr().out
    assert "已授权" in out

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    longrun_hook.main([])
    assert capsys.readouterr().out.strip() == ""


def test_audit_records_session_lease_paths_and_hashes(project, capsys):
    target = project / "mod.jar"
    target.write_text("before", encoding="utf-8")
    _send(project, "/yes --path mod.jar 修复 jar", "sess-A", capsys)
    assert _write(project, "mod.jar", "sess-A", capsys) == "allow"
    target.write_text("after", encoding="utf-8")
    longrun_hook.handle_post_tool_use(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "cwd": str(project),
            "session_id": "sess-A",
            "tool_input": {"file_path": str(target)},
        }
    )
    entries = _audit_entries(project)
    yes = [e for e in entries if e.get("action") == "yes"][-1]
    assert yes["session_id"] == "sess-A"
    assert yes["turn_id"] == 1
    assert yes["lease_id"]
    assert yes["scope"] == "session"
    assert yes["allowed_ops"] == ["write_file"]
    assert any(str(p).endswith("mod.jar") for p in yes["allowed_paths"])
    assert yes["reason"] == "修复 jar"

    write = [e for e in entries if e.get("action") == "write"][-1]
    assert write["session_id"] == "sess-A"
    assert write["turn_id"] == 1
    assert write["lease_id"] == yes["lease_id"]
    assert write["op"] == "write_file"
    assert write["target_realpath"] == session_state.canonical_path(target)
    assert write["before_hash"] == hashlib.sha256(b"before").hexdigest()
    assert write["scope"] == "session"

    result = [e for e in entries if e.get("action") == "write_result"][-1]
    assert result["session_id"] == "sess-A"
    assert result["lease_id"] == yes["lease_id"]
    assert result["before_hash"] == hashlib.sha256(b"before").hexdigest()
    assert result["after_hash"] == hashlib.sha256(b"after").hexdigest()
