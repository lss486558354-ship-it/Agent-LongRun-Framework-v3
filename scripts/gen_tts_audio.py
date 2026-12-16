#!/usr/bin/env python3
"""预生成 LongRun 播报的固定片段（edge-tts，需联网，只需跑一次）。

产物写到 `skills/longrun-tts/audio/`，随仓库分发 —— 使用者不需要装 TTS。
运行时只对**变量**（项目名、分钟数）现场合成。

用法::

    python scripts/gen_tts_audio.py

全部片段用同一个音色/语速/音调，保证拼接后听感一致：

    voice = zh-CN-XiaoxiaoNeural   rate = -5%   pitch = +0Hz
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

VOICE = "zh-CN-XiaoxiaoNeural"
RATE = "-5%"
PITCH = "+0Hz"

OUT_DIR = Path(__file__).resolve().parent.parent / "skills" / "longrun-tts" / "audio"

# 固定短语（clip 名 → 文本）
CLIPS: dict[str, str] = {
    "start_writable": "开始任务，本轮可写",
    "start_readonly": "开始任务，当前只读",
    "done": "本轮任务结束",
    "flash_prefix": "开始任务，还剩",
    "flash_suffix": "分钟可写",
}

_NUM = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九"]


def zh_num(n: int) -> str:
    """0-99 的中文读法。"""
    if n < 10:
        return _NUM[n]
    tens, ones = divmod(n, 10)
    head = "十" if tens == 1 else _NUM[tens] + "十"
    return head if ones == 0 else head + _NUM[ones]


async def _synth(text: str) -> bytes:
    import edge_tts

    communicate = edge_tts.Communicate(text, VOICE, rate=RATE, pitch=PITCH)
    buf = bytearray()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            buf.extend(chunk["data"])
    return bytes(buf)


def synth_with_retry(text: str, retries: int = 6) -> bytes:
    for attempt in range(retries + 1):
        try:
            data = asyncio.run(_synth(text))
            if data:
                return data
        except Exception as exc:  # noqa: BLE001
            print(f"  retry {attempt + 1}: {type(exc).__name__}")
        time.sleep(1.2)
    raise RuntimeError(f"合成失败: {text!r}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    jobs: list[tuple[str, str]] = list(CLIPS.items())
    for n in range(1, 61):
        jobs.append((f"num_{n:02d}", zh_num(n)))

    for name, text in jobs:
        path = OUT_DIR / f"{name}.mp3"
        if path.is_file() and path.stat().st_size > 0:
            continue
        data = synth_with_retry(text)
        path.write_bytes(data)
        print(f"✓ {name}.mp3  {len(data):>6} B  {text!r}")

    print(f"\n完成：{len(list(OUT_DIR.glob('*.mp3')))} 个片段 → {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())