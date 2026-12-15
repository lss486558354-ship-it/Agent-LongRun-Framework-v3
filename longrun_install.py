"""把 LongRun 写门禁安装到 Claude Code（用户级）。

    agent-longrun hooks install            # 安装/更新
    agent-longrun hooks uninstall          # 移除
    agent-longrun hooks status             # 查看当前状态

安装做三件事：

1. 在 `~/.claude/settings.json` 注册三个 hook（PreToolUse / UserPromptSubmit /
   SessionStart），全部指向一个稳定的启动器。
2. 生成 `~/.claude/commands/{yes,no,longrun-init,longrun-flash,longrun-off}.md`
   —— 必须是**真实存在的 slash command**，否则 Claude Code 会把 `/yes`
   当成未知命令，请求根本到不了 UserPromptSubmit hook。
3. 把运行所需的模块复制到 `~/.local/share/longrun/`。

为什么复制模块而不是直接引用仓库路径：仓库可能被移动或删除，而
`settings.json` 里的路径是写死的。副本让门禁在仓库不在了之后依然能启动
（虽然那时 LongRun 本身也缺了，门禁会 fail-closed —— 这正是期望行为）。

卸载只删自己写进去的条目，不动用户其他配置。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

HOOK_MARKER = "share/longrun/hook"
SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
COMMANDS_DIR = Path.home() / ".claude" / "commands"
STATE_DIR = Path.home() / ".local" / "share" / "longrun"

# 运行时需要的模块：hook、它的依赖，以及授权动作要用到的 LongRun 本体。
MODULES = (
    "longrun_hook.py",
    "audit_log.py",
    "danger_ops.py",
    "flash_mode.py",
    "workflow_manager.py",
    "state_machine.py",
    "memory_client.py",
)

COMMANDS: dict[str, tuple[str, str, str]] = {
    # name: (description, 标题行, 正文说明)
    "yes": (
        "LongRun 授权本轮写入（最高权限）",
        "/yes [-r <项目>] [原因]",
        "给当前项目的 LongRun 门禁授权**本轮**写入。\n\n"
        "- 只覆盖当前一轮，写完应 checkpoint() 收回\n"
        "- 这是最高权限：flash 模式下禁止的危险操作（git push、rm -rf 等）也能放行\n"
        '- 授权外部项目：`/yes -r "D:/其他项目" 原因`（路径含空格要加引号）',
    ),
    "no": (
        "LongRun 收回写权限",
        "/no [-r <项目>]",
        "收回当前项目的写权限，回到只读。\n\n"
        "只影响租约，不影响 flash 模式。",
    ),
    "longrun-init": (
        "在当前项目初始化 LongRun（.longrun 状态机），只读启动",
        "/longrun-init [-r <项目>]",
        "在当前项目根目录初始化 LongRun 状态机。\n\n"
        "这一步只建任务，**权限仍是只读**。要写入，下一步发送 `/yes`。\n"
        "已有任务时不会重置，只报告当前状态。",
    ),
    "longrun-flash": (
        "LongRun FLASH 模式：一段时间内持续可写（默认 15 分钟）",
        "/longrun-flash [分钟] [原因]",
        "开启 flash 模式：指定时间内可连续写入，无需每轮 `/yes`。\n\n"
        "到期自动失效。**危险操作仍被禁止**（git push、rm -rf 等），需要单独 `/yes`。\n"
        "结束请发送 `/longrun-off`。",
    ),
    "longrun-off": (
        "关闭 LongRun FLASH 模式，恢复严格模式",
        "/longrun-off [-r <项目>]",
        "关闭 flash 模式，回到「每次写入都需要 `/yes`」。\n\n"
        "只关闭 flash，不影响当前轮的 `/yes` 租约。",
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


def launcher_path() -> Path:
    return STATE_DIR / ("hook.cmd" if os.name == "nt" else "hook.sh")


def write_runtime() -> Path:
    """把 hook 及其依赖复制到稳定位置，并生成启动器。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    for name in MODULES:
        src = package_dir() / name
        if src.is_file():
            shutil.copy2(src, STATE_DIR / name)

    launcher = launcher_path()
    if os.name == "nt":
        content = (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "PY={sys.executable}"\r\n'
            'if not exist "%PY%" set "PY=python"\r\n'
            'set "PYTHONPATH=%~dp0"\r\n'
            f'"%PY%" "%~dp0longrun_hook.py" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
    else:
        content = (
            "#!/bin/sh\n"
            'here=$(dirname "$0")\n'
            f'PYTHONPATH="$here" exec "{sys.executable}" "$here/longrun_hook.py" "$@"\n'
        )
    launcher.write_text(content, encoding="utf-8", newline="")
    if os.name != "nt":
        launcher.chmod(0o755)
    return launcher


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


def _is_ours(entry: dict) -> bool:
    return HOOK_MARKER in json.dumps(entry, ensure_ascii=False)


def _hook_entry(command: str, matcher: str | None = None) -> dict:
    item: dict = {"hooks": [{"type": "command", "command": command, "timeout": 30000}]}
    if matcher:
        item["matcher"] = matcher
    return item


def _command_body(name: str, launcher: Path) -> str:
    desc, title, note = COMMANDS[name]
    cmd = str(launcher).replace("\\", "/")
    return (
        "---\n"
        f"description: {desc}\n"
        "---\n\n"
        f"# {title}\n\n"
        "## 执行\n\n"
        "以下命令会由 hook 读取 stdin 完成实际操作，输出到 stdout：\n\n"
        "```bash\n"
        f'printf \'{{"prompt":"{title.split()[0]} $ARGUMENTS","cwd":"%s"}}\' "$PWD" '
        f'| "{cmd}"\n'
        "```\n\n"
        "## 说明\n\n"
        f"{note}\n\n"
        "把脚本输出原样转述给用户，不要加工。\n"
    )


def install() -> int:
    launcher = write_runtime()
    cmd = str(launcher).replace("\\", "/")

    data = load_settings()
    hooks = data.setdefault("hooks", {})
    entries = {
        "PreToolUse": _hook_entry(cmd, "Write|Edit|MultiEdit|NotebookEdit|Bash"),
        "UserPromptSubmit": _hook_entry(cmd),
        "SessionStart": _hook_entry(cmd),
    }
    for event, entry in entries.items():
        bucket = hooks.setdefault(event, [])
        bucket[:] = [e for e in bucket if not _is_ours(e)]
        bucket.append(entry)
    save_settings(data)
    print(f"✅ 已注册 hook：{cmd}")

    COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
    for name in COMMANDS:
        (COMMANDS_DIR / f"{name}.md").write_text(
            _command_body(name, launcher), encoding="utf-8"
        )
        print(f"✅ 已生成 /{name}")

    print("\n下一步：在任意项目里发送 /longrun-init 初始化，再 /yes 授权写入。")
    return 0


def uninstall() -> int:
    if SETTINGS_PATH.is_file():
        data = load_settings()
        hooks = data.get("hooks", {})
        removed = 0
        for event in list(hooks):
            before = len(hooks[event])
            hooks[event] = [e for e in hooks[event] if not _is_ours(e)]
            removed += before - len(hooks[event])
            if not hooks[event]:
                del hooks[event]
        save_settings(data)
        print(f"✅ 已移除 {removed} 个 hook 条目")

    for name in COMMANDS:
        path = COMMANDS_DIR / f"{name}.md"
        if path.is_file():
            path.unlink()
            print(f"✅ 已移除 /{name}")

    if STATE_DIR.is_dir():
        shutil.rmtree(STATE_DIR, ignore_errors=True)
        print(f"✅ 已清理 {STATE_DIR}")
    return 0


def status() -> int:
    print(f"仓库：{package_dir()}")
    print(f"运行时：{STATE_DIR} {'✓' if STATE_DIR.is_dir() else '✗'}")
    for name in MODULES:
        ok = (STATE_DIR / name).is_file()
        print(f"  {name}: {'✓' if ok else '✗'}")

    data = load_settings()
    hooks = data.get("hooks", {})
    for event in ("PreToolUse", "UserPromptSubmit", "SessionStart"):
        mine = [e for e in hooks.get(event, []) if _is_ours(e)]
        print(f"  {event}: {'已注册' if mine else '未注册'}")

    installed = [n for n in COMMANDS if (COMMANDS_DIR / f"{n}.md").is_file()]
    print(f"命令：{', '.join('/' + n for n in installed) if installed else '无'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    _utf8()
    parser = argparse.ArgumentParser(prog="agent-longrun hooks")
    parser.add_argument("action", choices=("install", "uninstall", "status"))
    args = parser.parse_args(argv)
    if args.action == "install":
        return install()
    if args.action == "uninstall":
        return uninstall()
    return status()


if __name__ == "__main__":
    sys.exit(main())