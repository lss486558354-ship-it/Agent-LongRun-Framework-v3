# v0.5.0 — Companion Release + Claude Code Write Gate

This release is coordinated with **agent-memory-router 0.3.0**. The checkpoint
commit protocol, recovery order, journal semantics, state schema, and public
API are unchanged from v0.4.1.

## Added: Claude Code write gate

LongRun's single-turn write lease used to be advisory — a rule an agent could
ignore. This release makes it a real gate.

```bash
pip install -e .
agent-longrun hooks install
```

Then, in any project:

```text
/longrun-init          初始化（只读）
/yes                   授权本轮写入
/no                    收回
/longrun-flash 30      30 分钟内连续可写（危险操作仍禁止）
/longrun-off           关闭 flash
```

### How it works

`agent-longrun hooks install` registers three hooks in
`~/.claude/settings.json`:

| Event | Purpose |
|---|---|
| `PreToolUse` | Reads `<project>/.longrun/state.json`; denies writes unless the current turn holds a lease |
| `UserPromptSubmit` | Handles `/yes`, `/no`, `/longrun-flash`, `/longrun-off` |
| `SessionStart` | Reports the current gate state |

It also copies the runtime modules to `~/.local/share/longrun/` so the gate
keeps working if the repository moves or disappears, and generates the five
slash commands into `~/.claude/commands/`.

### Failure policy

The gate is **fail-closed**. If the state file is unreadable, or the hook
itself raises, the write is denied. A gate that silently allows on error is
not a gate.

This applies to the gate's own author during development: a broken hook
blocks every write, including the fix.

### Authorization levels

```text
/yes        single-turn lease — releases everything, including destructive ops
   ↓
flash       continuous writes for a bounded window; destructive ops still denied
   ↓
read-only   everything denied
```

Destructive operations recognized by flash mode's blocklist include recursive
delete, `git push`, `git reset --hard`, `git clean`, registry edits, disk
operations, force-kill, and download-and-execute pipelines. A match is
conservative: false positives cost one `/yes`, false negatives cost data.

### Cross-project authorization

```text
/yes -r "D:/other/project" 原因
```

The target project is authorized for one turn, and both sides record it:

```json
{"ts": "...", "actor": "<发起方>", "target": "<目标>", "action": "yes",
 "reason": "...", "turn": 2}
```

The same record is appended to `<target>/.longrun/audit.jsonl` and to
`~/.local/share/longrun/audit.jsonl`.

### Config-change detection

Claude Code reads `settings.json` at session start. If the file changes
mid-session, the gate warns that the session may still apply the old rules.
It does not block: a timing artifact should not interrupt work.

## Added: per-CLI state isolation

Every CLI / agent holds its own lease:

```text
<project>/.longrun/claude/state.json    Claude Code
<project>/.longrun/codex/state.json     Codex
```

Without isolation, `/yes` in Claude Code unlocked Codex as a side effect —
two agents sharing one lock, each able to open the door for the other.

- `StateStore(root, profile=...)`, `LongRunAgent(root=..., profile=...)`
- Omitting `profile` keeps the v0.4 layout `<root>/.longrun/`
- Profile names restricted to `[A-Za-z0-9_.-]`; `.` and `..` rejected because
  the value is joined into a filesystem path
- `agent-longrun hooks install --cli {claude,codex,all}` writes a launcher per
  CLI, each setting its own `LONGRUN_PROFILE`

Codex note: its hook must be manually trusted (`hooks/list` → `currentHash`).
An untrusted hook is silently skipped, which is fail-open.

## Added: voice announcements (longrun-tts)

`UserPromptSubmit` and `Stop` announce task start and completion, and nothing
else — no per-tool-call noise, no prompt echo, no turn number:

    <project> 开始任务，本轮可写
    <project> 开始任务，当前只读
    <project> 开始任务，还剩 N 分钟可写
    <project> 本轮任务结束

Fixed phrases are pre-generated with edge-tts and shipped in
`skills/longrun-tts/audio/` (5 phrases + `num_01..num_60`). The runtime only
synthesizes variables — the project name (cached under `<state>/tts_cache/`)
and the minutes number (read from `num_XX.mp3`). Anyone installing the repo
gets working announcements without a TTS dependency and without network.

When a local TTS engine is present — a `tts_local.py` exposing
`synthesize(text, cfg) -> bytes` next to `tts.py` — it is tried first;
edge-tts, the free cloud service, is the fallback. Synthesis and playback
failures are swallowed: a broken TTS must never change a gate decision.

Commands: `/tts-on` `/tts-off` `/tts-test` `/tts-status` `/tts-voice`
`/tts-rate` `/tts-pitch`. Config lives at `<state>/tts.json`, per CLI profile.

## Changed

- Version bumped to `0.5.0` for the release coordinated with
  `agent-memory-router 0.3.0`.
- Documentation and `PROJECT_INDEX.md` updated for the new version.

## Compatibility

- Existing v0.4 state files and journals load unchanged.
- No migration is required.
- Compatible with `agent-memory-router 0.3.0`, including relative raw paths
  and `--project_path auto`.
- Durability boundary is unchanged: process crash only; power-loss durability
  (fsync / SQLite `synchronous=FULL`) remains out of scope.

## Known limitations

- `hooks install` writes to the user-level `settings.json`. Sessions that
  started before installation are not governed by the gate; restart them.
- Without `-r`, `/yes` and `/no` act on the session's working directory.
- The dangerous-operation list is pattern-based, not a shell parser. It is a
  floor, not a proof.

## Verification

```text
python -m pytest tests -q
119 passed (router installed)
```

End-to-end checks run against a temporary project:

| Scenario | Result |
|---|---|
| write with no task | denied |
| write after `/longrun-init` | denied (read-only) |
| write after `/yes` | allowed |
| write after `/no` | denied |
| flash: ordinary write | allowed |
| flash: `git push` / `rm -rf` | denied |
| `/yes` then `git push` | allowed |
| cross-project `/yes -r` | target authorized, both audit logs written |
| corrupt state file | denied (fail-closed) |
