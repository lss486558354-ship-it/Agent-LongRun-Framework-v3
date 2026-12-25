"""Bare /yes approves pending requests derived from denied write attempts."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import longrun_hook
import session_state
from memory_client import InMemoryBackend
from workflow_manager import LongRunAgent


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LONGRUN_PROFILE", "claude")
    root = tmp_path / "proj"
    root.mkdir()
    agent = LongRunAgent(
        InMemoryBackend(), root=root, profile="claude", strict_memory=False
    )
    agent.start_task("pending request tests")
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


def _pre_detail(root: Path, tool: str, tool_input: dict, session_id: str, capsys):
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
        return "allow", ""
    data = json.loads(out.splitlines()[-1])
    hso = data.get("hookSpecificOutput") or {}
    return str(hso.get("permissionDecision") or ""), str(
        hso.get("permissionDecisionReason") or ""
    )


def _write_detail(root: Path, rel: str, session_id: str, capsys):
    return _pre_detail(root, "Write", {"file_path": str(root / rel)}, session_id, capsys)


def _store(root: Path) -> session_state.SessionStore:
    return session_state.SessionStore(root / ".longrun" / "claude")


def _ident(session_id: str) -> session_state.SessionIdentity:
    return session_state.SessionIdentity(
        session_id,
        session_state.session_key_for(session_id),
        "test",
    )


def _session(root: Path, session_id: str) -> dict:
    return _store(root).load_session(_ident(session_id))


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


def test_denied_write_creates_pending_and_bare_yes_approves_exact_path(project, capsys):
    decision, reason = _write_detail(project, "mod.jar", "sess-A", capsys)
    assert decision == "deny"
    assert "待批准" in reason
    assert "mod.jar" in reason
    assert "/yes" in reason

    sess = _session(project, "sess-A")
    pending = sess["pending_request"]
    assert isinstance(pending, dict)
    assert pending["tool"] == "Write"
    assert pending["op"] == "write_file"
    assert pending["turn_id"] == 0
    assert pending["allowed_paths"] == [
        session_state.canonical_path(project / "mod.jar")
    ]
    assert pending["allowed_ops"] == ["write_file"]
    pending_id = pending["pending_id"]

    text = _send(project, "/yes", "sess-A", capsys)
    assert "已批准" in text
    assert "mod.jar" in text

    sess = _session(project, "sess-A")
    assert sess["pending_request"] is None
    lease = sess["active_lease"]
    assert lease["turn_id"] == 1
    assert lease["allowed_ops"] == ["write_file"]
    assert lease["allowed_paths"] == [
        session_state.canonical_path(project / "mod.jar")
    ]

    assert _write_detail(project, "mod.jar", "sess-A", capsys)[0] == "allow"
    assert _write_detail(project, "other.txt", "sess-A", capsys)[0] == "deny"

    entries = _audit_entries(project)
    deny = [e for e in entries if e.get("action") == "deny"][0]
    assert deny["pending_id"] == pending_id
    assert deny["session_id"] == "sess-A"
    yes = [e for e in entries if e.get("action") == "yes"][-1]
    assert yes["pending_id"] == pending_id
    assert yes["pending_tool"] == "Write"
    assert yes["pending_target"] == "mod.jar"
    assert yes["approval_source"] == "pending"
    assert yes["allowed_ops"] == ["write_file"]
    assert yes["allowed_paths"] == [
        session_state.canonical_path(project / "mod.jar")
    ]
    assert yes["session_id"] == "sess-A"
    assert yes["turn_id"] == 1
    assert yes["lease_id"]


def test_bare_yes_without_pending_does_not_authorize(project, capsys):
    text = _send(project, "/yes", "sess-A", capsys)
    assert "没有" in text
    assert "--path" in text
    assert _session(project, "sess-A")["active_lease"] is None
    assert _write_detail(project, "mod.jar", "sess-A", capsys)[0] == "deny"


def test_pending_expires_and_bare_yes_rejects(project, capsys):
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    store = _store(project)
    ident = _ident("sess-A")
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        sess["pending_request"]["expires_at"] = time.time() - 1
        store.save_session(sess)
    text = _send(project, "/yes", "sess-A", capsys)
    assert "没有有效" in text or "过期" in text
    sess = _session(project, "sess-A")
    assert sess["pending_request"] is None
    assert sess["active_lease"] is None
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"


def test_pending_task_or_turn_mismatch_rejected(project, capsys):
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    store = _store(project)
    ident = _ident("sess-A")
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        sess["pending_request"]["task_id"] = "T_other"
        store.save_session(sess)
    text = _send(project, "/yes", "sess-A", capsys)
    assert "没有有效" in text
    assert _session(project, "sess-A")["active_lease"] is None

    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        sess["pending_request"]["turn_id"] = 99
        store.save_session(sess)
    text = _send(project, "/yes", "sess-A", capsys)
    assert "没有有效" in text
    assert _session(project, "sess-A")["active_lease"] is None


def test_ordinary_message_invalidates_pending(project, capsys):
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    assert isinstance(_session(project, "sess-A")["pending_request"], dict)
    _send(project, "继续", "sess-A", capsys)
    assert _session(project, "sess-A")["pending_request"] is None
    text = _send(project, "/yes", "sess-A", capsys)
    assert "没有" in text
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"


def test_second_denial_does_not_overwrite_existing_pending(project, capsys):
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    first = _session(project, "sess-A")["pending_request"]
    decision, reason = _write_detail(project, "b.txt", "sess-A", capsys)
    assert decision == "deny"
    assert "已有待批准" in reason
    assert "a.txt" in reason
    sess = _session(project, "sess-A")
    assert sess["pending_request"]["pending_id"] == first["pending_id"]
    assert sess["pending_request"]["allowed_paths"] == [
        session_state.canonical_path(project / "a.txt")
    ]
    _send(project, "/yes", "sess-A", capsys)
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "allow"
    assert _write_detail(project, "b.txt", "sess-A", capsys)[0] == "deny"


def test_pending_is_session_scoped(project, capsys):
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    text = _send(project, "/yes", "sess-B", capsys)
    assert "没有" in text
    assert _session(project, "sess-B")["active_lease"] is None
    assert _write_detail(project, "a.txt", "sess-B", capsys)[0] == "deny"

    _send(project, "/yes", "sess-A", capsys)
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "allow"
    assert _write_detail(project, "a.txt", "sess-B", capsys)[0] == "deny"


def test_bare_yes_approves_bash_pending_with_command_shown(project, capsys):
    command = "echo hi > out.txt"
    decision, reason = _pre_detail(
        project, "Bash", {"command": command}, "sess-A", capsys
    )
    assert decision == "deny"
    assert "待批准" in reason
    assert command in reason
    pending = _session(project, "sess-A")["pending_request"]
    assert pending["tool"] == "Bash"
    assert pending["op"] == "bash"
    assert pending["allowed_ops"] == ["bash"]
    assert pending["allowed_paths"] == [session_state.canonical_path(project)]
    assert pending["command"] == command

    text = _send(project, "/yes", "sess-A", capsys)
    assert "已批准" in text
    assert _pre_detail(project, "Bash", {"command": command}, "sess-A", capsys)[0] == "allow"


def test_no_clears_pending(project, capsys):
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    pending_id = _session(project, "sess-A")["pending_request"]["pending_id"]
    text = _send(project, "/no", "sess-A", capsys)
    assert "取消" in text
    sess = _session(project, "sess-A")
    assert sess["pending_request"] is None
    assert sess["active_lease"] is None
    no_entry = [e for e in _audit_entries(project) if e.get("action") == "no"][-1]
    assert no_entry["pending_id"] == pending_id


def test_explicit_yes_clears_pending_and_uses_explicit_scope(project, capsys):
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"
    text = _send(project, "/yes --path b.txt", "sess-A", capsys)
    assert "已授权" in text
    sess = _session(project, "sess-A")
    assert sess["pending_request"] is None
    assert sess["active_lease"]["allowed_paths"] == [
        session_state.canonical_path(project / "b.txt")
    ]
    text = _send(project, "/yes", "sess-A", capsys)
    assert "没有" in text
    assert _write_detail(project, "b.txt", "sess-A", capsys)[0] == "allow"
    assert _write_detail(project, "a.txt", "sess-A", capsys)[0] == "deny"


def test_denied_outside_project_does_not_create_pending(project, capsys):
    outside = project.parent / "outside.txt"
    decision, _reason = _pre_detail(
        project, "Write", {"file_path": str(outside)}, "sess-A", capsys
    )
    assert decision == "deny"
    assert _session(project, "sess-A")["pending_request"] is None
    text = _send(project, "/yes", "sess-A", capsys)
    assert "没有" in text
