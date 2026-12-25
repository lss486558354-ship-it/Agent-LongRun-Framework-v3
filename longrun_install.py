"""把 LongRun 写门禁安装到各个 CLI（用户级），按 CLI 隔离状态。

    agent-longrun hooks install                  # 安装 Claude Code
    agent-longrun hooks install --cli codex      # 安装 Codex
    agent-longrun hooks install --cli all        # 全部
    agent-longrun hooks uninstall [--cli ...]
    agent-longrun hooks status

**每个 CLI 一个 profile。** 状态目录：

    <项目>/.longrun/claude/state.json     Claude Code 的租约
    <项目>/.longrun/codex/state.json      Codex 的租约

不隔离的话，你在 Claude Code 里 `/yes` 会顺带把 Codex 解锁 —— 两个 Agent
共享一把锁，等于谁都能替对方开门。

每个 CLI 的启动器各自设好 `LONGRUN_PROFILE`，hook 据此读写自己的状态。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
COMMANDS_DIR = Path.home() / ".claude" / "commands"
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"


def _default_state_dir() -> Path:
    """运行时目录**必须不含空格**。

    hook 命令由 shell 解析（Linux/macOS 上 Claude Code 走 `/bin/sh -c`）。
    路径里有空格时 `C:/Users/Marine Liu/.../hook.cmd` 会被切成
    `C:/Users/Marine` + `Liu/...`，直接 Exit 127 —— 而 hook 失败意味着
    门禁根本没运行，写操作照常通过（fail-open）。

    Windows 用户名几乎总带空格，所以优先落到盘根下的短路径。
    """
    override = os.environ.get("LONGRUN_HOME")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        for drive in ("D:", "C:", "E:"):
            candidate = Path(f"{drive}/longrun")
            try:
                if candidate.parent.is_dir():
                    return candidate
            except OSError:
                continue
        return Path.home() / ".longrun"
    return Path.home() / ".local" / "share" / "longrun"


STATE_DIR = _default_state_dir()

# 运行时需要的模块：hook、它的依赖，以及授权动作要用到的 LongRun 本体。
MODULES = (
    "longrun_hook.py",
    "audit_log.py",
    "danger_ops.py",
    "flash_mode.py",
    "session_state.py",
    "workflow_manager.py",
    "state_machine.py",
    "memory_client.py",
    "readonly_fs_mcp.py",
    "tts.py",
)

# CLI → profile 名。profile 只允许 [A-Za-z0-9_.-]，见 state_machine._PROFILE_RE。
CLI_PROFILES: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
}

COMMANDS: dict[str, tuple[str, str, str]] = {
    "yes": (
        "LongRun 批准待处理写入请求，或显式预授权当前会话本轮写入",
        "/yes  # 批准待处理请求；或 /yes --path <项目内路径>... [--op write_file|bash]... [--scope session|project] [--ttl 30m] [-r <项目>] [原因]",
        "默认直接发送裸 **`/yes`**：批准 Agent 刚才被门禁拒绝的待处理请求（范围由被拒工具和路径推导并由系统校验），无需手输路径。\n\n"
        "- 显式预授权时才用 `--path` 声明可写路径（可重复；`--path .` 表示项目根）；reason 只进审计，不算权限\n"
        "- 默认 `--op write_file`、`--scope session`（仅当前会话当前轮，默认 60 分钟）\n"
        "- 授权 Bash 需同时 `--path .` 与 `--op bash`（Bash 无法按路径约束）\n"
        "- 跨会话共享必须显式 `--scope project --ttl 30m`，审计会高亮\n"
        "- 只覆盖当前一轮，写完应 checkpoint() 收回",
    ),
    "no": (
        "LongRun 收回当前会话的写租约",
        "/no [-r <项目>]",
        "收回当前会话的写租约，以及本会话签发的项目级租约。\n\n"
        "不影响其他会话，也不影响 flash 模式。",
    ),
    "longrun-init": (
        "在当前项目初始化 LongRun（.longrun 状态机），只读启动",
        "/longrun-init [-r <项目>]",
        "在当前项目根目录初始化 LongRun 状态机。\n\n"
        "这一步只建任务，**权限仍是只读**。要写入，下一步发送 `/yes --path ...`。\n"
        "已有任务时不会重置，只报告当前状态。",
    ),
    "longrun-flash": (
        "LongRun FLASH 模式（仅当前会话，限时 + 声明路径/操作）",
        "/longrun-flash [分钟] [--path <路径>]... [--op write_file|bash]... [原因]",
        "开启当前会话的限时连续写入（默认 15 分钟）。\n\n"
        "- 默认路径为项目根、操作为 write_file + bash；可用 --path/--op 收紧\n"
        "- 到期自动失效；危险操作（git push、rm -rf 等）仍被禁止，需要 /yes\n"
        "- 结束请发送 `/longrun-off`。",
    ),
    "longrun-off": (
        "关闭当前会话的 LongRun FLASH 模式",
        "/longrun-off [-r <项目>]",
        "关闭当前会话的 flash 模式，回到「每次写入都需要 `/yes`」。\n\n"
        "只关闭本会话的 flash，不影响当前轮的 `/yes` 租约。",
    ),
}


def _utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def package_dir() -> Path:
    return Path(__file__).resolve().parent


def hook_marker(cli: str) -> str:
    """识别「我们的」hook 条目。

    用启动器的实际路径做标记，而不是写死 `share/longrun` —— 运行时目录
    可能被 LONGRUN_HOME 改到别处，写死会让 status 认不出自己装的条目。
    """
    return str(launcher_path(cli)).replace("\\", "/")


def launcher_path(cli: str) -> Path:
    state = STATE_DIR / cli
    return state / ("hook.cmd" if os.name == "nt" else "hook.sh")


def write_runtime() -> None:
    """运行时模块放一份共享副本；启动器每个 CLI 一份，各自带 profile。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    for name in MODULES:
        src = package_dir() / name
        if src.is_file():
            shutil.copy2(src, STATE_DIR / name)

    # TTS 固定播报片段（预生成，随仓库分发）：复制到 <STATE_DIR>/audio
    audio_src = package_dir() / "skills" / "longrun-tts" / "audio"
    if audio_src.is_dir():
        audio_dst = STATE_DIR / "audio"
        audio_dst.mkdir(parents=True, exist_ok=True)
        for mp3 in audio_src.glob("*.mp3"):
            shutil.copy2(mp3, audio_dst / mp3.name)


def write_launcher(cli: str) -> Path:
    profile = CLI_PROFILES[cli]
    launcher = launcher_path(cli)
    launcher.parent.mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        content = (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "PY={sys.executable}"\r\n'
            'if not exist "%PY%" set "PY=python"\r\n'
            f'set "LONGRUN_PROFILE={profile}"\r\n'
            f'set "PYTHONPATH={STATE_DIR}"\r\n'
            f'"%PY%" "{STATE_DIR / "longrun_hook.py"}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
    else:
        content = (
            "#!/bin/sh\n"
            f'export LONGRUN_PROFILE="{profile}"\n'
            f'export PYTHONPATH="{STATE_DIR}"\n'
            f'exec "{sys.executable}" "{STATE_DIR / "longrun_hook.py"}" "$@"\n'
        )
    launcher.write_text(content, encoding="utf-8", newline="")
    if os.name != "nt":
        launcher.chmod(0o755)
    return launcher


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------


def load_settings() -> dict:
    if not SETTINGS_PATH.is_file():
        return {}
    raw = SETTINGS_PATH.read_text(encoding="utf-8").strip()
    return json.loads(raw) if raw else {}


def save_settings(data: dict) -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


# 任何指向 LongRun 运行时的 hook 都算我们的。用宽匹配而不是精确 marker：
# 旧版本装过的条目（不同路径布局）必须能被清掉，否则会和新条目并存，
# 其中一个指向已经不存在的文件，每次调用都 Exit 127。
_OUR_MARKERS = (
    "longrun/hook",
    "longrun\\hook",
    "longrun/claude/hook",
    "longrun\\claude\\hook",
    "longrun-init.cmd",
)


def _is_ours(entry: dict, marker: str = "") -> bool:
    text = json.dumps(entry, ensure_ascii=False).replace("\\\\", "\\")
    return any(m in text for m in _OUR_MARKERS) or (marker and marker in text)


def _hook_entry(command: str, matcher: str | None = None) -> dict:
    # 命令必须整体加引号：Claude Code 在 POSIX 下用 `/bin/sh -c` 执行 hook，
    # 路径含空格时会被 shell 切开，Exit 127，门禁等于没装。
    if " " in command and not command.startswith('"'):
        command = f'"{command}"'
    item: dict = {"hooks": [{"type": "command", "command": command, "timeout": 30000}]}
    if matcher:
        item["matcher"] = matcher
    return item


def _command_body(name: str, launcher: Path) -> str:
    """生成 slash command 的提示词正文。

    不再让模型用 Bash 去调用 hook 脚本 —— 真正的授权由宿主在
    UserPromptSubmit 事件里直接派发 hook 完成（结果会出现在上下文中）。
    让 Agent 自己跑 hook 等于把「自我授权」的口子留着。
    """
    desc, title, note = COMMANDS[name]
    return (
        "---\n"
        f"description: {desc}\n"
        "---\n\n"
        f"# {title}\n\n"
        "该指令由宿主的 `UserPromptSubmit` hook 直接处理，结果会出现在上下文中。\n"
        "**不要**用 Bash 调用 LongRun hook 脚本或授权脚本。\n\n"
        f"用户参数：$ARGUMENTS\n\n"
        "## 说明\n\n"
        f"{note}\n\n"
        "把上下文里的 LongRun 处理结果原样转述给用户，不要加工。\n"
    )


def install_claude() -> int:
    launcher = write_launcher("claude")
    cmd = str(launcher).replace("\\", "/")
    marker = hook_marker("claude")

    data = load_settings()
    hooks = data.setdefault("hooks", {})
    entries = {
        "PreToolUse": _hook_entry(cmd, "Write|Edit|MultiEdit|NotebookEdit|Bash"),
        "PostToolUse": _hook_entry(cmd, "Write|Edit|MultiEdit|NotebookEdit|Bash"),
        "UserPromptSubmit": _hook_entry(cmd),
        # Stop 负责结束播报：「<项目名> 完成任务」。
        "Stop": _hook_entry(cmd),
        "SessionStart": _hook_entry(cmd),
    }
    for event, entry in entries.items():
        bucket = hooks.setdefault(event, [])
        bucket[:] = [e for e in bucket if not _is_ours(e, marker)]
        bucket.append(entry)
    save_settings(data)
    print(f"✅ Claude Code 门禁：{cmd}")

    COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
    for name in COMMANDS:
        (COMMANDS_DIR / f"{name}.md").write_text(
            _command_body(name, launcher), encoding="utf-8"
        )
    print(f"✅ 已生成 {len(COMMANDS)} 个 slash command")
    return 0


# ---------------------------------------------------------------------------
# Codex
# ----------------------------------------------------------------------------


def install_codex() -> int:
    launcher = write_launcher("codex")
    cmd = str(launcher).replace("\\", "/")

    if not CODEX_CONFIG.is_file():
        print(f"⚠️ 未找到 {CODEX_CONFIG}，跳过 Codex（先运行一次 codex 生成配置）")
        return 0

    text = CODEX_CONFIG.read_text(encoding="utf-8")
    marker = hook_marker("codex")

    # 移除**所有** LongRun 相关的表：PreToolUse 块与 hooks.state 授信表。
    # 块边界必须认 `[`（普通表）而不只是 `[[`（数组表）—— 否则
    # `[hooks.state."..."]` 会被当成上一个块的续行一起吃进去，清理失效，
    # 每次重装就多叠一份，最后 hooks/list 里全是悬空条目。
    lines = text.splitlines()
    kept: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        if stripped.startswith("["):
            j = i + 1
            block = [line]
            while j < len(lines) and not lines[j].lstrip().startswith("["):
                block.append(lines[j])
                j += 1
            joined = "\n".join(block).lower()
            if "longrun" in joined or "gate_hook" in joined:
                i = j
                continue
        kept.append(line)
        i += 1

    text = "\n".join(kept).rstrip() + "\n"

    block = (
        "\n[[hooks.PreToolUse]]\n"
        "matcher = '.*'\n\n"
        "[[hooks.PreToolUse.hooks]]\n"
        "type = 'command'\n"
        "# 无空格可执行路径：Codex 不经 shell 拉起命令，带空格会启动失败，\n"
        "# 而启动失败被当作放行。\n"
        f"command = '{cmd}'\n"
        "timeout = 30\n"
    )
    text += block

    # hook 授信：key 形如 <config>:pre_tool_use:<i>:0，hash 由 Codex 计算。
    # 这里只提示，不猜 hash —— 猜错会让 hook 处于 modified 状态被跳过。
    text += (
        "\n# ⚠️ 装好后运行 `codex app-server` → hooks/list 取 currentHash，\n"
        "# 在 [hooks.state.\"<key>\"] 里填 trusted_hash / trusted_content_hash。\n"
        "# 未授信的 hook 会被 Codex 静默跳过（fail-open）。\n"
    )

    CODEX_CONFIG.write_text(text, encoding="utf-8")
    print(f"✅ Codex 门禁已写入 {CODEX_CONFIG}")
    print("⚠️ 还需手动授信：见文件末尾注释。未授信时 hook 会被静默跳过。")
    return 0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def install(cli: str = "claude") -> int:
    _utf8()
    write_runtime()
    targets = list(CLI_PROFILES) if cli == "all" else [cli]
    rc = 0
    for target in targets:
        if target == "claude":
            rc |= install_claude()
        elif target == "codex":
            rc |= install_codex()
        else:
            print(f"❌ 不支持的 CLI：{target}", file=sys.stderr)
            rc = 2
    if rc == 0:
        print("\n下一步：在项目里发送 /longrun-init（Claude Code），再 /yes 授权写入。")
    return rc


def uninstall(cli: str = "all") -> int:
    _utf8()
    targets = list(CLI_PROFILES) if cli == "all" else [cli]
    for target in targets:
        if target == "claude" and SETTINGS_PATH.is_file():
            marker = hook_marker("claude")
            data = load_settings()
            hooks = data.get("hooks", {})
            for event in list(hooks):
                hooks[event] = [e for e in hooks[event] if not _is_ours(e, marker)]
                if not hooks[event]:
                    del hooks[event]
            save_settings(data)
            for name in COMMANDS:
                path = COMMANDS_DIR / f"{name}.md"
                if path.is_file():
                    path.unlink()
            print("✅ 已移除 Claude Code 门禁")
        elif target == "codex" and CODEX_CONFIG.is_file():
            print("ℹ️ Codex：请手动删除 config.toml 中的 LongRun PreToolUse 块")
        state = STATE_DIR / CLI_PROFILES.get(target, target)
        if state.is_dir():
            shutil.rmtree(state, ignore_errors=True)
    return 0


def status() -> int:
    _utf8()
    print(f"仓库：{package_dir()}")
    print(f"运行时：{STATE_DIR}")
    for name in MODULES:
        ok = (STATE_DIR / name).is_file()
        print(f"  {name}: {'✓' if ok else '✗'}")

    for cli in CLI_PROFILES:
        launcher = launcher_path(cli)
        print(f"{cli}: 启动器 {'✓' if launcher.is_file() else '✗'}", end="")
        if cli == "claude":
            data = load_settings()
            marker = hook_marker("claude")
            mine = [
                ev for ev in ("PreToolUse", "UserPromptSubmit", "Stop", "SessionStart")
                if any(_is_ours(e, marker) for e in data.get("hooks", {}).get(ev, []))
            ]
            print(f"  hook: {len(mine)}/4", end="")
        else:
            if CODEX_CONFIG.is_file():
                has = hook_marker("codex") in CODEX_CONFIG.read_text(encoding="utf-8").replace(chr(92), "/")
                print(f"  hook: {'✓' if has else '✗'}", end="")
        print(f"  profile: {CLI_PROFILES[cli]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-longrun hooks")
    parser.add_argument("action", choices=("install", "uninstall", "status"))
    parser.add_argument(
        "--cli",
        choices=("claude", "codex", "all"),
        default="claude",
        help="目标 CLI，默认 claude",
    )
    args = parser.parse_args(argv)
    if args.action == "install":
        return install(args.cli)
    if args.action == "uninstall":
        return uninstall(args.cli)
    return status()


if __name__ == "__main__":
    sys.exit(main())