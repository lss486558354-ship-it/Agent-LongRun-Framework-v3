"""Codex 只读文件通道 —— 给「读得到、写不了」的场景用。

背景：Codex 的写门禁（``gate_hook.py``）拦截 ``apply_patch`` 与 ``Bash``。
但 Codex 读文件也走 shell（``Get-Content``），于是纯阅读场景也被挡住。
不能靠白名单放行只读命令：``Get-Content a; Remove-Item -Recurse b`` 这类
链式命令没法可靠判定，白名单等于假装有门禁。

这里给 Codex 一条结构上就不具备写能力的通道：只暴露 list / read / grep
三个只读工具，且只能触达 ``--root`` 指定的目录。读取本身不是写操作，
与 LongRun 的 ``rules/03-execution-boundary.md`` 一致。

启动时由 ``--root`` 钉死可访问范围：Codex 以项目根为 cwd 拉起 MCP 子进程，
所以在 ``~/.codex/config.toml`` 里写 ``--root .`` 即可按项目隔离。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "缺少 mcp 依赖。用 agent-memory-router 的 venv：\n"
        "  C:\\Users\\Marine Liu\\.agent-memory-router\\venv\\Scripts\\python.exe\n"
        f"原始错误：{exc}"
    ) from exc


INSTRUCTIONS = """\
这是项目的只读文件通道。用于在不持有 LongRun 写租约时读取文本：

- list_files：列出目录（可递归、可过滤后缀）
- read_file：读一个文本文件；大文件用 offset/limit 分块
- grep_files：在目录内搜索正则，返回命中行

三个工具都**不能写**。改文件仍然必须走 LongRun：
start_task → enable_writes(原因) → apply_patch / shell。

读长篇正文时按块读，不要一次把整本塞进上下文。
"""

mcp = MCPServer(
    name="longrun-readonly-fs",
    version="0.1.0",
    instructions=INSTRUCTIONS,
)

# 启动时由 --root 决定；只允许访问这个根下面。
ROOT: Path = Path.cwd()
MAX_READ_BYTES = 512 * 1024


def _ok(payload: dict[str, Any]) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False, indent=2)


def _err(message: str, hint: str = "") -> str:
    payload: dict[str, Any] = {"ok": False, "error": message}
    if hint:
        payload["hint"] = hint
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _resolve(raw: str) -> Path:
    """把用户传的路径解析到 ROOT 之内；越界直接拒绝。"""
    candidate = Path(str(raw or "."))
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    resolved = candidate.expanduser().resolve()
    resolved.relative_to(ROOT)  # 越界抛 ValueError
    return resolved


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


@mcp.tool()
def list_files(path: str = ".", recursive: bool = False, suffix: str = "") -> str:
    """列出目录下的文件。

    Args:
        path: 相对项目根（或绝对）目录，默认项目根。
        recursive: 是否递归子目录，默认否。
        suffix: 只返回该后缀的文件，例如 ".txt" 或 ".md"；留空返回全部。

    Returns:
        JSON：{ok, root, entries:[{path, size, is_dir}]}，path 相对项目根。
    """
    try:
        base = _resolve(path)
    except (OSError, ValueError):
        return _err(f"路径不在可读范围内：{path!r}", "只允许访问项目根目录以内。")
    if not base.is_dir():
        return _err(f"不是目录：{path!r}")

    it = base.rglob("*") if recursive else base.iterdir()
    entries: list[dict[str, Any]] = []
    for item in sorted(it):
        try:
            item.relative_to(ROOT)
        except ValueError:
            continue  # 符号链接跑到根外，跳过
        if item.is_dir():
            if suffix:
                continue
            entries.append({"path": str(item.relative_to(ROOT)), "size": 0, "is_dir": True})
            continue
        if suffix and item.suffix.lower() != suffix.lower():
            continue
        try:
            size = item.stat().st_size
        except OSError:
            continue
        entries.append({"path": str(item.relative_to(ROOT)), "size": size, "is_dir": False})

    return _ok({"root": str(ROOT), "count": len(entries), "entries": entries})


@mcp.tool()
def read_file(path: str, offset: int = 0, limit: int = 0) -> str:
    """读取一个文本文件。

    Args:
        path: 相对项目根（或绝对）的文件路径。
        offset: 起始字符位置，默认 0。大文件分块读时用它往后翻。
        limit: 最多返回的字符数，默认 0 表示读到结尾（上限 512 KiB）。

    Returns:
        JSON：{ok, path, total_chars, offset, returned_chars, has_more, text}
    """
    try:
        target = _resolve(path)
    except (OSError, ValueError):
        return _err(f"路径不在可读范围内：{path!r}", "只允许访问项目根目录以内。")
    if not target.is_file():
        return _err(f"不是文件或不存在：{path!r}")
    if target.stat().st_size > MAX_READ_BYTES and limit <= 0 and offset <= 0:
        return _err(
            f"文件过大（{target.stat().st_size} 字节）",
            "用 offset/limit 分块读，不要一次读完整本。",
        )
    try:
        text = _read_text(target)
    except OSError as exc:
        return _err(f"读取失败：{exc}")

    total = len(text)
    start = max(0, int(offset or 0))
    if limit and limit > 0:
        end = min(total, start + int(limit))
    else:
        end = total
    chunk = text[start:end]
    return _ok(
        {
            "path": str(target.relative_to(ROOT)),
            "total_chars": total,
            "offset": start,
            "returned_chars": len(chunk),
            "has_more": end < total,
            "next_offset": end if end < total else None,
            "text": chunk,
        }
    )


@mcp.tool()
def grep_files(pattern: str, path: str = ".", suffix: str = ".txt", limit: int = 200) -> str:
    """在目录内按正则搜索，返回命中行。

    Args:
        pattern: Python 正则。
        path: 搜索起点，默认项目根。
        suffix: 只看该后缀文件，默认 ".txt"；留空表示全部文本文件。
        limit: 最多返回命中行数，默认 200。

    Returns:
        JSON：{ok, pattern, count, matches:[{path, line, text}]}
    """
    import re as _re

    try:
        rx = _re.compile(pattern)
    except _re.error as exc:
        return _err(f"正则无效：{exc}")
    try:
        base = _resolve(path)
    except (OSError, ValueError):
        return _err(f"路径不在可读范围内：{path!r}", "只允许访问项目根目录以内。")

    files = [base] if base.is_file() else sorted(base.rglob("*"))
    matches: list[dict[str, Any]] = []
    for item in files:
        if len(matches) >= limit:
            break
        if not item.is_file():
            continue
        if suffix and item.suffix.lower() != suffix.lower():
            continue
        try:
            item.relative_to(ROOT)
            text = _read_text(item)
        except (OSError, ValueError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                matches.append(
                    {"path": str(item.relative_to(ROOT)), "line": lineno, "text": line[:400]}
                )
                if len(matches) >= limit:
                    break

    return _ok({"pattern": pattern, "count": len(matches), "matches": matches})


def main(argv: list[str] | None = None) -> int:
    global ROOT
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="LongRun 只读文件通道")
    parser.add_argument(
        "--root",
        default=".",
        help="允许访问的项目根目录，默认 cwd。越界路径一律拒绝。",
    )
    parser.add_argument("--check", action="store_true", help="只自检，不启动服务")
    args = parser.parse_args(argv)

    ROOT = Path(args.root).expanduser().resolve()
    if not ROOT.is_dir():
        print(f"错误：--root 不是目录：{ROOT}", file=sys.stderr)
        return 2

    if args.check:
        print("✅ 只读文件通道自检通过")
        print(f"   根目录：{ROOT}")
        print(f"   文件数：{sum(1 for p in ROOT.rglob('*') if p.is_file())}")
        print("   工具：list_files, read_file, grep_files（均不可写）")
        return 0

    mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
