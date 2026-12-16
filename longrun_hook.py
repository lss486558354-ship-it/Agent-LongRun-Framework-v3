"""Claude Code hook 入口：把 LongRun 的单轮写租约变成真实的写门禁。

一个文件服务三种 hook 事件，按 stdin 里的 `hook_event_name` 分派：

    PreToolUse        写操作前检查租约（Write/Edit/Bash 等）
    UserPromptSubmit  处理 /yes /no /longrun-flash /longrun-off
    SessionStart      会话开始时提示当前门禁状态

设计约束：

* **不构造 LongRunAgent。** 它的 `__init__` 会撤销磁盘上的写租约 ——
  第二个进程一构造，就把要检查的租约作废了。这里只读 `state.json`。
* **fail-closed。** 读不到状态、解析失败、代码抛异常，一律拒绝写操作。
  宁可挡住正常写入，也不能让门禁静默失效。
* **配置变更只警告不阻断。** `settings.json` 在会话启动后被改过时，
  当前会话可能仍按旧规则判断；强行拒绝会因时序误判打断工作，所以放行
  但明确告知用户重启。

安装：`agent-longrun hooks install`，见 longrun_install.py。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import audit_log
import danger_ops
import flash_mode

try:
    import tts  # noqa: F401

    _HAS_TTS = True
except Exception:  # noqa: BLE001 - 缺依赖时静默降级
    tts = None  # type: ignore
    _HAS_TTS = False

WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"})

DEFAULT_FLASH_MINUTES = flash_mode.DEFAULT_MINUTES

SETTINGS_PATH = Path.home() / ".claude" / "settings.json"

# 授权类脚本：它们要写 .longrun，必须能在只读项目里运行。
AUTH_SCRIPTS = frozenset({"longrun_hook.py"})

_SHELL_CHAIN = re.compile(r"[;&|`\n]|\$\(")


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
    cwd = payload.get("cwd") or os.getcwd()
    return Path(str(cwd)).expanduser().resolve()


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


def _turn_of(state: dict[str, Any] | None) -> int | None:
    if state is None:
        return None
    turn = state.get("turn_index")
    try:
        return int(turn) if turn is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 门禁判定
# ---------------------------------------------------------------------------


def is_auth_script_call(command: str) -> bool:
    """判断命令是否只是调用授权脚本。

    不能用子串匹配 —— `echo "longrun_hook.py" && rm -rf /` 会被误放行。
    要求：无 shell 拼接符；每个脚本 token 都在白名单内；至少命中一个。
    """
    if not command.strip() or _SHELL_CHAIN.search(command):
        return False
    hit = False
    for raw in command.replace('"', " ").replace("'", " ").split():
        name = raw.strip().replace("\\", "/").rsplit("/", 1)[-1]
        if name.lower().endswith((".py", ".cmd", ".exe", ".bat", ".ps1")):
            if name not in AUTH_SCRIPTS:
                return False
            hit = True
    return hit


def gate_reason(
    state: dict[str, Any] | None,
    tool: str,
    root: Path,
    tool_input: dict[str, Any],
) -> str | None:
    """返回拒绝理由；None 表示放行。优先级：单轮租约 > flash > 拒绝。

    单轮租约（/yes）是最高权限：它连 flash 模式下被禁止的危险操作也放行。
    所以危险操作判断必须在「是否持有有效租约」**之后** —— 先看租约，
    租约有效就直接放行，没有租约才轮到 flash 的限制。
    """
    flash = flash_mode.read(state_dir(root))

    status = str((state or {}).get("status") or "")
    access = str((state or {}).get("access_mode") or "")
    turn = (state or {}).get("turn_index")
    lease = (state or {}).get("write_lease_turn")
    task_id = (state or {}).get("task_id", "?")
    archive_pending = bool((state or {}).get("archive_pending"))

    if archive_pending:
        return (
            f"LongRun 门禁：任务 {task_id} 有断点待归档（archive_pending=true）。"
            f"「{tool}」被拒绝。先补档（resume / retry_pending_checkpoint）。"
        )

    leased = (
        state is not None
        and status == "in_progress"
        and access == "writable"
        and lease is not None
        and turn is not None
        and int(lease) == int(turn)
    )

    if leased:
        return None

    # flash 模式下，危险操作仍然禁止（需要 /yes 的单轮租约，而上面已经
    # 确认没有有效租约）。
    if flash is not None and tool == "Bash":
        hit = danger_ops.detect(str(tool_input.get("command") or ""))
        if hit is not None:
            left = flash_mode.remaining_seconds(state_dir(root))
            return (
                f"LongRun 门禁：flash 模式不放行危险操作（{hit}）。「{tool}」被拒绝。\n"
                f"需要 /yes 显式授权（最高权限，只覆盖一轮）。flash 剩余 "
                f"{left // 60} 分 {left % 60} 秒。"
            )

    if flash is not None:
        return None

    if state is None:
        where = state_dir(root).relative_to(root).as_posix()
        profile = current_profile() or "default"
        return (
            f"LongRun 门禁：{root} 的 {profile} 配置没有活动任务"
            f"（{where}/state.json 不存在）。「{tool}」被拒绝。\n"
            "发送 /longrun-init 初始化，或 /longrun-flash 临时开放写入。"
        )

    if status != "in_progress":
        return (
            f"LongRun 门禁：任务 {task_id} 状态为 {status or '未知'}，不是 in_progress。"
            f"「{tool}」被拒绝。发送 /yes 恢复执行态，或 /longrun-flash 临时开放。"
        )
    if access != "writable":
        return (
            f"LongRun 门禁：当前是只读/对话态（access_mode={access or '未知'}）。"
            f"「{tool}」被拒绝。\n发送 /yes 授权本轮，或 /longrun-flash 临时开放写入。"
        )
    return (
        f"LongRun 门禁：写租约已过期（write_lease_turn={lease}, turn_index={turn}）。"
        f"「{tool}」被拒绝。租约只对授权那一轮有效，发送 /yes 重新授权。"
    )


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
        )
    except Exception:  # noqa: BLE001 - 审计失败不阻断
        pass


# ---------------------------------------------------------------------------
# 授权动作（需要 LongRunAgent）
# ---------------------------------------------------------------------------


def _agent(root: Path, strict_memory: bool = False):
    """构造用于授权动作的 agent。

    这里用 `InMemoryBackend`，不用 `LocalMemoryBackend`：

    授权只需要改 `state.json`（热状态），不需要写记忆库。而记忆库依赖
    agent-memory-router，多一个外部依赖就意味着门禁更容易起不来。
    门禁起不来的后果是 fail-closed —— 整个项目直接不可写。
    """
    from memory_client import InMemoryBackend
    from workflow_manager import LongRunAgent

    return LongRunAgent(
        InMemoryBackend(),
        root=root,
        profile=current_profile(),
        strict_memory=False,
    )


def do_begin_turn(root: Path, actor: Path | None = None) -> str:
    """推进到新轮次，收回上一轮的写租约。

    每条普通用户消息都调一次。不做的话，一次 `/yes` 会永久有效：
    `turn_index` 不变，`write_lease_turn` 就一直等于它，门禁永远不会再拦。
    这正是「一轮授权」失效的原因。
    """
    agent = _agent(root)
    state = agent.status()
    if state is None:
        return ""
    if state.get("status") != "in_progress":
        return ""
    before = state.get("write_lease_turn")
    try:
        agent.begin_turn("新的用户消息")
    except Exception:  # noqa: BLE001 - 轮次推不进不该阻断对话
        return ""
    if before is not None:
        _audit(root, "turn", "新轮次，收回上一轮租约", turn=_turn_of(agent.status()), actor=actor)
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
        "要写入，发送 /yes。"
    )


def do_yes(root: Path, reason: str, actor: Path | None = None) -> str:
    agent = _agent(root)
    state = agent.status()
    if state is None:
        agent.start_task(f"{root.name} 上的任务")
        st = agent.enable_writes(reason)
        _audit(root, "yes", reason, turn=_turn_of(st.to_dict()), actor=actor)
        return f"✅ LongRun：已建任务并授权本轮写入（原因：{reason}）。"

    status = state.get("status")
    if status in ("completed", "failed"):
        return f"⚠️ LongRun：任务已处于终态（{status}），无法授权。"
    if status != "in_progress":
        agent.resume()
    agent.begin_turn("用户 /yes 授权")
    st = agent.enable_writes(reason)
    _audit(root, "yes", reason, turn=_turn_of(st.to_dict()), actor=actor)
    data = st.to_dict()
    return (
        f"✅ LongRun：本轮已授权（轮次 {data.get('turn_index')}，原因：{reason}）。"
        "写入完成后应 checkpoint() 收回租约。"
    )


def do_no(root: Path, actor: Path | None = None) -> str:
    agent = _agent(root)
    if agent.status() is None:
        return "⚠️ LongRun：当前项目没有活动任务。"
    agent.disable_writes("用户 /no 收回")
    _audit(root, "no", "用户 /no 收回", actor=actor)
    return "✅ LongRun：已收回写权限，当前为只读。"


def do_flash(root: Path, arg: str, actor: Path | None = None) -> str:
    minutes = DEFAULT_FLASH_MINUTES
    reason = ""
    if arg:
        head, _, tail = arg.partition(" ")
        if head.isdigit():
            minutes = int(head)
            reason = tail.strip()
        else:
            reason = arg
    data = flash_mode.enable(state_dir(root), minutes, reason)
    _audit(root, "flash", reason, actor=actor)
    suffix = f"（原因：{reason}）" if reason else ""
    return (
        f"⚠️ LongRun FLASH 已开启{suffix}：{data['minutes']} 分钟内可连续写入，"
        "无需每轮 /yes。\n"
        "危险操作（git push、rm -rf、注册表、磁盘等）仍然禁止，需要 /yes。\n"
        "结束请发送 /longrun-off；超时自动失效。"
    )


def do_off(root: Path, actor: Path | None = None) -> str:
    if flash_mode.disable(state_dir(root)):
        _audit(root, "off", actor=actor)
        return "✅ LongRun FLASH 已关闭，恢复为严格模式（每次写入需要 /yes）。"
    return "ℹ️ 当前没有开启 flash 模式。"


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

    if tool == "Bash" and is_auth_script_call(str(tool_input.get("command") or "")):
        return 0

    try:
        root = project_root(payload)
        state = load_state(root)
        warning = config_change_warning()
        reason = gate_reason(state, tool, root, tool_input)
        paths = audit_log.extract_paths(tool, tool_input)

        if reason is not None:
            _audit(root, "deny", reason.split("\n")[0], tool, paths, _turn_of(state))
            emit_pre("deny", reason + (f"\n\n{warning}" if warning else ""))
            return 0

        _audit(root, "write", "", tool, paths, _turn_of(state))
        if warning:
            emit_pre("allow", warning)
        return 0
    except Exception as exc:  # noqa: BLE001 - fail closed
        try:
            emit_pre(
                "deny",
                "LongRun 门禁无法读取状态文件，按 fail-closed 拒绝本次写操作："
                f"{type(exc).__name__}: {exc}",
            )
        except Exception:  # noqa: BLE001
            pass
        return 0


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
    """解析 `-r/--root <路径>` 与授权原因。

    不带 -r 时目标就是当前 cwd。路径含空格加引号：
        /yes -r "D:/some path" 原因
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
        return f"✅ 音调已设为 {value}"

    return (
        "用法：/tts-on | /tts-off | /tts-test | /tts-status\n"
        "      /tts-voice <xiaoxiao|yunxi|yunyang|yunjian|xiaoyi>\n"
        "      /tts-rate <-50%..+50%> | /tts-pitch <-20Hz..+20Hz>"
    )


def _say_received(root: Path) -> None:
    """收到任务时播报能否写入。只报状态，不念用户输入。"""
    if not _HAS_TTS:
        return
    try:
        state = load_state(root)
        flash_left = flash_mode.remaining_seconds(state_dir(root))
        writable = False
        turn = None
        if state is not None:
            turn = _turn_of(state)
            writable = (
                state.get("status") == "in_progress"
                and state.get("access_mode") == "writable"
                and state.get("write_lease_turn") == state.get("turn_index")
            )
        if flash_left > 0:
            writable = True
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

    # 普通消息：推进轮次，收回上一轮的写租约。
    # 这是「一轮授权」成立的前提 —— 没有这一步，turn_index 永远不变，
    # write_lease_turn 就一直匹配，一次 /yes 会永久生效。
    # `/yes` / `/no` / `/longrun-*` 是授权指令，不推进轮次。
    if not head.startswith("/"):
        do_begin_turn(actor)
        _say_received(actor)
        return 0
    # 授权与配置类指令不推进轮次；其余一切（含未知的 /xxx）都当作普通消息。
    command_words = (
        "/yes", "/no", "/longrun-init", "/longrun-flash", "/longrun-off",
    )
    is_config = head.startswith("/tts-")
    if head not in command_words and not is_config:
        do_begin_turn(actor)
        _say_received(actor)
        return 0

    try:
        if head == "/yes":
            target, reason = parse_target(rest.strip(), actor)
            if not target.is_dir():
                emit_context(f"❌ LongRun：目标项目不存在 {target}")
                return 0
            text = do_yes(target, reason or "用户 /yes 授权", actor)
            emit_context(text + _cross_note(target, actor))

        elif head == "/no":
            target, _ = parse_target(rest.strip(), actor)
            emit_context(do_no(target, actor) + _cross_note(target, actor))

        elif head == "/longrun-init":
            target, _ = parse_target(rest.strip(), actor)
            if not target.is_dir():
                emit_context(f"❌ LongRun：目标项目不存在 {target}")
                return 0
            emit_context(do_init(target, actor) + _cross_note(target, actor))

        elif head == "/longrun-flash":
            target, reason = parse_target(rest.strip(), actor)
            if not target.is_dir():
                emit_context(f"❌ LongRun：目标项目不存在 {target}")
                return 0
            emit_context(do_flash(target, reason, actor) + _cross_note(target, actor))

        elif head.startswith("/tts"):
            target, _ = parse_target(rest.strip(), actor)
            emit_context(do_tts(target, head, rest.strip()) + _cross_note(target, actor))

        elif head == "/longrun-off":
            target, _ = parse_target(rest.strip(), actor)
            emit_context(do_off(target, actor) + _cross_note(target, actor))
    except Exception as exc:  # noqa: BLE001
        emit_context(f"❌ LongRun 操作失败：{type(exc).__name__}: {exc}")
    return 0


def handle_session_start(payload: dict[str, Any]) -> int:
    try:
        root = project_root(payload)
        state = load_state(root)
    except Exception:  # noqa: BLE001
        return 0
    if state is None:
        return 0
    left = flash_mode.remaining_seconds(state_dir(root))
    flash = f"，flash 剩余 {left // 60} 分 {left % 60} 秒" if left else ""
    emit_context(
        f"LongRun：任务 {state.get('task_id')} {state.get('status')} / "
        f"{state.get('access_mode')}{flash}。写操作需要 /yes 或 /longrun-flash。",
        event="SessionStart",
    )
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
    if event == "UserPromptSubmit":
        return handle_user_prompt(payload)
    if event == "SessionStart":
        return handle_session_start(payload)
    if event == "Stop":
        return handle_stop(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())