"""状态隔离：不同 CLI / Agent 的写租约必须互不影响。

没有隔离时，Claude Code 里 `/yes` 会顺带把 Codex 解锁 —— 两个 Agent
共享一把锁，谁都能替对方开门。
"""

from __future__ import annotations

import pytest

from memory_client import InMemoryBackend
from state_machine import StateStore, _normalize_profile
from workflow_manager import LongRunAgent


def _agent(root, profile=None):
    return LongRunAgent(InMemoryBackend(), root=root, profile=profile, strict_memory=False)


def test_state_dir_without_profile_keeps_legacy_layout(tmp_path):
    store = StateStore(tmp_path)
    assert store.dir == tmp_path / ".longrun"
    assert store.path == tmp_path / ".longrun" / "state.json"


def test_state_dir_with_profile_is_nested(tmp_path):
    store = StateStore(tmp_path, profile="codex")
    assert store.dir == tmp_path / ".longrun" / "codex"
    assert store.path == tmp_path / ".longrun" / "codex" / "state.json"


def test_profiles_do_not_share_state(tmp_path):
    claude = _agent(tmp_path, profile="claude")
    codex = _agent(tmp_path, profile="codex")

    claude.start_task("claude task")
    claude.enable_writes("claude approved")

    assert claude.status()["access_mode"] == "writable"
    # codex 没有任务，不该被 claude 的授权影响
    assert codex.status() is None


def test_write_lease_is_per_profile(tmp_path):
    claude = _agent(tmp_path, profile="claude")
    codex = _agent(tmp_path, profile="codex")

    claude.start_task("claude task")
    codex.start_task("codex task")

    claude.enable_writes("claude approved")
    codex.enable_writes("codex approved")

    # 各自持有自己的租约
    claude.require_writable("claude write")
    codex.require_writable("codex write")

    # 收回 claude 不影响 codex
    claude.disable_writes("claude done")
    with pytest.raises(Exception):
        claude.require_writable("claude write")
    codex.require_writable("codex write")


def test_default_profile_is_independent_from_named_profile(tmp_path):
    legacy = _agent(tmp_path)
    named = _agent(tmp_path, profile="claude")

    legacy.start_task("legacy task")
    named.start_task("named task")

    assert (tmp_path / ".longrun" / "state.json").is_file()
    assert (tmp_path / ".longrun" / "claude" / "state.json").is_file()


@pytest.mark.parametrize("bad", ["..", "a/b", "a\\b", "C:x", "", "x" * 65])
def test_invalid_profile_rejected(bad):
    if bad == "":
        assert _normalize_profile(bad) is None
    elif bad == "x" * 65:
        with pytest.raises(ValueError):
            _normalize_profile(bad)
    else:
        if bad in ("a/b", "a\\b", "C:x", ".."):
            with pytest.raises(ValueError):
                _normalize_profile(bad)
        else:
            _normalize_profile(bad)


def test_valid_profile_names_pass():
    for name in ("claude", "codex", "agent_1", "my-agent", "v2.0"):
        assert _normalize_profile(name) == name


def test_begin_turn_revokes_previous_lease(tmp_path):
    """每轮新消息必须收回上一轮租约，否则一次 /yes 永久有效。"""
    agent = _agent(tmp_path, profile="claude")
    agent.start_task("task")
    agent.enable_writes("approved")

    assert agent.status()["access_mode"] == "writable"
    turn_before = agent.status()["turn_index"]

    agent.begin_turn("next message")

    state = agent.status()
    assert state["turn_index"] == turn_before + 1
    assert state["access_mode"] == "read_only"
    assert state["write_lease_turn"] is None
