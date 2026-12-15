"""Flash 模式：当前项目在一段时间内持续可写，无需每轮 /yes。

与单轮写租约的区别：

    单轮租约（/yes）   写在 state.json 的 write_lease_turn，一轮一授权
    flash 模式         独立的 .longrun/flash 文件，带到期时间

**为什么不复用 state.json：** flash 是临时豁免，不该污染 LongRun 的
审计历史；恢复时删掉文件即可，状态机不受影响。

**危险操作不放行：** flash 期间 git push、rm -rf 之类仍被拒绝，
必须用 /yes（最高权限）单独授权。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

DEFAULT_MINUTES = 15
MAX_MINUTES = 480


def flash_path(root: Path) -> Path:
    return root / ".longrun" / "flash"


def enable(root: Path, minutes: int = DEFAULT_MINUTES, reason: str = "") -> dict:
    minutes = max(1, min(MAX_MINUTES, int(minutes)))
    now = time.time()
    data = {
        "expires_at": now + minutes * 60,
        "started_at": now,
        "minutes": minutes,
        "reason": reason,
    }
    path = flash_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def disable(root: Path) -> bool:
    path = flash_path(root)
    if path.is_file():
        path.unlink()
        return True
    return False


def read(root: Path) -> dict | None:
    """返回有效的 flash 状态；过期或不存在返回 None（并顺手清理过期文件）。"""
    path = flash_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    expires = data.get("expires_at")
    if not isinstance(expires, (int, float)) or time.time() >= expires:
        try:
            path.unlink()
        except OSError:
            pass
        return None
    return data


def remaining_seconds(root: Path) -> int:
    data = read(root)
    if data is None:
        return 0
    return max(0, int(data["expires_at"] - time.time()))


def describe(root: Path) -> str:
    data = read(root)
    if data is None:
        return "flash：未开启"
    left = remaining_seconds(root)
    return f"flash：剩余 {left // 60} 分 {left % 60} 秒（共 {data.get('minutes')} 分钟）"