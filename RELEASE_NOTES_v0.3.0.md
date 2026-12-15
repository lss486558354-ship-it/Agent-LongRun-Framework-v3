Runtime contracts for long-running LLM agents: a 7-state task machine, a
single-turn write lease, and project-scoped memory.

## Highlights

- **Single-turn write lease**: `enable_writes()` binds write permission to the
  current `turn_index`. `begin_turn()`, `end_turn()`, `checkpoint()`, `resume()`,
  and `recover_from_memory()` revoke it. A stale lease raises
  `WriteGateViolation` even if `access_mode` still says `writable`.
- **One-command demo**: `agent-longrun demo` walks through
  checkpoint → resume → lease expiry → re-authorization.
- **73 tests** (1 skipped), CI on Python 3.10–3.12.
- **English README** + `README.zh-CN.md`.
- Router discovery works with a pip-installed `agent-memory-router`.

## Install

```bash
python -m pip install "agent-memory-router @ git+https://github.com/lss486558354-ship-it/agent-memory-router-v2.git"
python -m pip install "agent-longrun-framework @ git+https://github.com/lss486558354-ship-it/Agent-LongRun-Framework-v3.git"

agent-longrun demo
```

Expected final line:

```text
OK: checkpoint -> resume -> single-turn write lease -> finish
```

## Compatibility

- v0.2 state files without `turn_index` / `write_lease_turn` load as read-only.
- The host must call `begin_turn()` on each new user message; `resume()` already
  starts one turn.

## Security & white-hat challenge

Two design-level targets are open for white-hat review. Full PoCs should go
through GitHub Security Advisories / private vulnerability reporting; please do
not open a public issue with a working exploit.

- **Target 1 — checkpoint marker injection (bounty).** One checkpoint record
  must contain exactly one trusted marker; `recover_from_memory()` must restore
  the real task or fail. Craft input through `task_desc` / `phase` / `summary` /
  `next_step` / `decisions` and show an attacker-chosen `task_id` or
  `next_step`. Acceptance: minimal PoC + a failing pytest + fix proposal.
- **Target 2 — orphan checkpoint after a failed CAS (challenge).** A checkpoint
  memory that lost the state CAS must never win recovery. Show a repeatable
  concurrent timeline in which the loser is selected (or prove it cannot be).
  Acceptance: minimal timeline + reproducible failing test.

Rewards are negotiated per submission; credit is public after coordinated
disclosure. Same-host, same-user replacement of `.longrun/state.lock` or direct
edits to `.longrun/state.json` are outside the application-level threat model
and are not bounty targets.

## Links

- Changelog: https://github.com/lss486558354-ship-it/Agent-LongRun-Framework-v3/blob/main/CHANGELOG.md
- Quickstart: https://github.com/lss486558354-ship-it/Agent-LongRun-Framework-v3#quickstart
