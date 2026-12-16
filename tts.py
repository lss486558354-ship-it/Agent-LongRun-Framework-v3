"""LongRun 关键时刻播报：接 Edge 神经网络语音。

只在**关键时刻**说话，不逐条播报工具调用 —— 逐条播报会淹没真正重要的信号：
授权、拒绝、任务建立、flash 到期。

播报点（对应 hook 事件）：

    UserPromptSubmit  /yes 授权成功      → 说"已授权，第 N 轮"
                      /no 收回           → 说"已收回"
                      /longrun-init      → 说"任务已建立，只读"
                      /longrun-flash     → 说"临时开放 N 分钟"
    PreToolUse        拒绝写操作          → 说"写入被拒绝"，简短说原因类别

播报本身**永远不能影响门禁判定**：合成失败、网络断开、播放异常都吞掉，
不能让一次 TTS 故障把写操作挡住或放行。

配置存在 `<状态目录>/tts.json`，按 CLI profile 隔离：

    {"enabled": true, "voice": "zh-CN-XiaoxiaoNeural",
     "rate": "-5%", "pitch": "+0Hz", "volume": 1.0}

直接用 edge-tts 合成，不依赖其他 skill 目录。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

# 中文音色：晓晓（女，温暖）、云希（男，沉稳）、云扬（男，播报感）
VOICES = {
    "xiaoxiao": "zh-CN-XiaoxiaoNeural",
    "yunxi": "zh-CN-YunxiNeural",
    "yunyang": "zh-CN-YunyangNeural",
    "yunjian": "zh-CN-YunjianNeural",
    "xiaoyi": "zh-CN-XiaoyiNeural",
}

DEFAULT = {
    "enabled": True,
    "voice": VOICES["xiaoxiao"],
    "rate": "-5%",
    "pitch": "+0Hz",
    "volume": 1.0,
}


def config_path(state_dir: Path) -> Path:
    return state_dir / "tts.json"


def load_config(state_dir: Path) -> dict[str, Any]:
    cfg = dict(DEFAULT)
    path = config_path(state_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except (OSError, ValueError):
            pass
    return cfg


def save_config(state_dir: Path, cfg: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    config_path(state_dir).write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _synthesize(text: str, cfg: dict[str, Any], *, retries: int = 2) -> bytes | None:
    """用 edge-tts 合成 mp3 字节。失败返回 None，绝不抛。

    edge-tts 走 Microsoft 的在线服务，实测偶发连接被拒（3 次里挂 1 次）。
    所以重试 1-2 次再放弃；总耗时约 2-4 秒，在 hook 超时范围内。
    """
    try:
        import asyncio

        import edge_tts
    except ImportError:
        return None

    async def run() -> bytes:
        communicate = edge_tts.Communicate(
            text,
            cfg["voice"],
            rate=cfg.get("rate", "-5%"),
            pitch=cfg.get("pitch", "+0Hz"),
        )
        buf = bytearray()
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)

    for attempt in range(retries + 1):
        try:
            data = asyncio.run(run())
            if data:
                return data
        except Exception:  # noqa: BLE001 - 网络/服务异常一律吞掉
            pass
        if attempt < retries:
            time.sleep(0.6)
    return None


def _play(mp3: bytes, volume: float) -> None:
    """播放 mp3。优先 pygame，失败退回系统播放器。"""
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".mp3")
    try:
        os.write(fd, mp3)
        os.close(fd)
        try:
            os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
            import contextlib
            import io

            with contextlib.redirect_stdout(io.StringIO()):
                import pygame.mixer

                pygame.mixer.init()
            pygame.mixer.music.set_volume(max(0.0, min(1.0, float(volume))))
            pygame.mixer.music.load(path)
            pygame.mixer.music.play()
            while pygame.mixer.music.get_busy():
                time.sleep(0.05)
            return
        except Exception:  # noqa: BLE001
            pass
        # 退回：Windows 端用 powershell 的 MediaPlayer
        if os.name == "nt":
            import subprocess

            subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    f'(New-Object Media.SoundPlayer "{path}").PlaySync()',
                ],
                check=False,
                capture_output=True,
                timeout=30,
            )
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def speak(text: str, state_dir: Path, *, blocking: bool = False) -> None:
    """播报一句话。任何失败都静默。

    **默认派生成独立进程播放。** 后台线程不行：hook 进程会被 Claude Code
    快速回收，线程跟着一起死，音频没放完就被切断。

    blocking=True 时在当前进同步播放（/tts-test 用，需要听完）。
    """
    if not text.strip():
        return
    cfg = load_config(state_dir)
    if not cfg.get("enabled", True):
        return

    payload = json.dumps({"text": text, "cfg": cfg}, ensure_ascii=False)

    def play_inline() -> None:
        mp3 = _synthesize(text, cfg)
        if mp3:
            try:
                _play(mp3, cfg.get("volume", 1.0))
            except Exception:  # noqa: BLE001
                pass

    if blocking:
        play_inline()
        return

    # 独立进程：hook 退出后它继续把话说完。
    try:
        import subprocess
        import sys

        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--say-stdin"],
            **kwargs,
        ).communicate(payload.encode("utf-8"), timeout=2)
    except Exception:  # noqa: BLE001 - 派生出问题就同步兜底
        try:
            threading.Thread(target=play_inline, daemon=False).start()
        except Exception:  # noqa: BLE001
            pass


def _cli() -> int:
    """独立进程入口：从 stdin 读 {text, cfg} 并播完。"""
    import sys

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    text = str(data.get("text") or "")
    cfg = data.get("cfg") or DEFAULT
    if not text:
        return 0
    mp3 = _synthesize(text, cfg)
    if mp3:
        try:
            _play(mp3, cfg.get("volume", 1.0))
        except Exception:  # noqa: BLE001
            pass
    return 0


# ---------------------------------------------------------------------------
# 关键时刻的文案
# ---------------------------------------------------------------------------


def say_received(state_dir: Path, writable: bool, turn: int | None, flash_left: int = 0) -> None:
    """开始任务：播报「项目名 开始任务」，再补一句能否写入。

    项目名取状态目录往上两级：`<root>/.longrun/<profile>` → `<root>`。
    """
    project = state_dir.resolve().parent.parent.name if state_dir.name else "项目"
    if writable:
        where = f"flash，还剩{flash_left // 60}分钟" if flash_left else (
            f"第{turn}轮" if turn else "本轮"
        )
        speak(f"{project} 开始任务，{where}可写", state_dir)
    else:
        speak(f"{project} 开始任务，当前只读", state_dir)


def say_done(state_dir: Path, summary: str = "") -> None:
    """本轮结束：播报「项目名 本轮任务结束」。

    summary 参数保留但不再播报 —— 摘要通常来自 next_step，读出来既长又
    泄露下一步计划，听众只要知道这一轮完了就够了。
    """
    project = state_dir.resolve().parent.parent.name if state_dir.name else "项目"
    speak(f"{project} 本轮任务结束", state_dir)


def say_test(state_dir: Path) -> None:
    speak("语音播报已就绪，当前音色试听中", state_dir, blocking=True)


if __name__ == "__main__":
    import sys as _sys

    raise SystemExit(_cli() if "--say-stdin" in _sys.argv else 0)
