---
name: longrun-tts
description: LongRun 任务开始/结束的语音播报（Edge 神经网络 TTS）。只在两个时刻说话：收到任务时说「<项目名> 开始任务，本轮可写/当前只读」，一轮结束时说「<项目名> 本轮任务结束」。包含音色/语速配置与 /tts-* 命令组。
---

# longrun-tts

LongRun 的关键时刻语音播报。接 Edge 神经网络语音（edge-tts，免费、无需 API key）。

## 播报什么

只在**两个时刻**说话：

| 时刻 | 内容 |
|---|---|
| 收到任务（UserPromptSubmit，非命令消息） | `<项目名> 开始任务，本轮可写 / 当前只读` |
| 一轮结束（Stop） | `<项目名> 本轮任务结束` |

**不逐条播报工具调用。** 逐条播报会淹没真正重要的信号，而且和别的语音 skill
重叠。也不念用户输入（prompt 可能很长，且会泄露刚输入的内容）。

## 实现位置

| 文件 | 作用 |
|---|---|
| `tts.py` | 合成（edge-tts）与播放（pygame，失败退系统播放器） |
| `longrun_hook.py` | `_say_received()`（开始）、`handle_stop()`（结束）调用 `tts` |
| `<状态目录>/tts.json` | 配置，按 CLI profile 隔离 |

状态目录 = `<项目根>/.longrun/<profile>/`（profile 一般是 `claude` 或 `codex`）。

占位符：

- `<项目名>` 取状态目录往上两级的目录名，即项目根目录的名字。
- 写权限看 `state.json`：`status=in_progress` **且** `access_mode=writable`
  **且** `write_lease_turn == turn_index`；或 flash 模式仍在有效期内。

## 命令

所有命令由 `UserPromptSubmit` hook 处理，属于配置类指令，**不推进轮次**。

| 命令 | 作用 |
|---|---|
| `/tts-on` / `/tts-off` | 开关语音播报 |
| `/tts-test` | 立即试听一句（同步播放，听完为止） |
| `/tts-status` | 显示开关、音色、语速、音调 |
| `/tts-voice <名字>` | 切换音色，见下表 |
| `/tts-rate <±N%>` | 语速，例如 `/tts-rate -10%` |
| `/tts-pitch <±NHz>` | 音调，例如 `/tts-pitch +20Hz` |

### 音色

| 名字 | 音色 ID | 风格 |
|---|---|---|
| `xiaoxiao`（默认） | `zh-CN-XiaoxiaoNeural` | 女，温暖 |
| `yunxi` | `zh-CN-YunxiNeural` | 男，沉稳 |
| `yunyang` | `zh-CN-YunyangNeural` | 男，播报感 |
| `yunjian` | `zh-CN-YunjianNeural` | 男 |
| `xiaoyi` | `zh-CN-XiaoyiNeural` | 女 |

也可以直接传完整音色 ID（以 `Neural` 结尾）。

### 配置示例

`<状态目录>/tts.json`：

```json
{
  "enabled": true,
  "voice": "zh-CN-XiaoxiaoNeural",
  "rate": "-5%",
  "pitch": "+0Hz",
  "volume": 1.0
}
```

## 依赖

```bash
pip install edge-tts pygame
```

- `edge-tts`：合成（需要联网访问 `speech.platform.bing.com`）
- `pygame`：播放 mp3；缺失时退回系统播放器（`Media.SoundPlayer`）

缺依赖**不会让门禁失效**：`longrun_hook.py` 里 `_HAS_TTS` 为 False 时
直接跳过播报，其余逻辑照常。

## 失败策略

**TTS 永远不能影响门禁判定。**

- 合成失败（断网、服务异常）→ 静默放弃，不放行也不拒绝任何写操作
- 播放失败 → 吞掉
- 配置读不到 → 用默认值

另外 edge-tts 走在线服务，实测偶发连接被拒（约 3 次挂 1 次）。
`_synthesize` 失败后重试 2 次（间隔 0.6 秒），再失败才放弃。

## 播放为什么用独立进程

hook 进程在 hook 返回后立刻被宿主回收，后台线程会跟着死，音频被截断。
所以 `speak()` 派生意个 `DETACHED_PROCESS` 子进程（`tts.py --say-stdin`）
把话说完；`/tts-test` 用 `blocking=True` 同步播放。

## 手动测试

```bash
cd D:/longrun
python -c "import sys; sys.path.insert(0, '.'); import tts; from pathlib import Path; tts.say_received(Path('D:/someproject/.longrun/claude'), False, 1)"
```

或直接发 `/tts-test`。
