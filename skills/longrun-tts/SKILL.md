---
name: longrun-tts
description: LongRun 任务开始/结束的语音播报。只在两个时刻说话：收到任务时说「<项目名> 开始任务，本轮可写/当前只读」，一轮结束时说「<项目名> 本轮任务结束」。固定短语预生成存仓库（audio/），运行时只合成变量（项目名、分钟数）；本地 TTS 优先，edge-tts 降级。
---

# longrun-tts

LongRun 的关键时刻语音播报。

## 播报什么

只在**两个时刻**说话：

| 时刻 | 内容 |
|---|---|
| 收到任务（UserPromptSubmit，非命令消息） | `<项目名> 开始任务，本轮可写 / 当前只读` |
| flash 生效时收到任务 | `<项目名> 开始任务，还剩 N 分钟可写` |
| 一轮结束（Stop） | `<项目名> 本轮任务结束` |

**不播报轮次编号**。**不逐条播报工具调用**。也不念用户输入。

## 架构：预生成固定片段 + 只合成变量

```
skills/longrun-tts/audio/          预生成片段（随仓库分发，git 里）
  start_writable.mp3               开始任务，本轮可写
  start_readonly.mp3               开始任务，当前只读
  done.mp3                         本轮任务结束
  flash_prefix.mp3                 开始任务，还剩
  flash_suffix.mp3                 分钟可写
  num_01.mp3 … num_60.mp3          一 … 六十

运行时：项目名 → 合成并缓存到 <状态目录>/tts_cache/
        分钟数（1-60）→ 直接读 num_XX.mp3，不联网
```

预生成片段是 `scripts/gen_tts_audio.py` 用 edge-tts 生成的（一次性，
需要联网）。**使用者不需要装 TTS，也不需要联网** —— 只要跑本仓库的
`agent-longrun hooks install`，`audio/` 会被复制到 `D:/longrun/audio`。

### 降级顺序

```
1. 预生成片段（本地文件，永远可用）
2. 本地 TTS 引擎：同目录放 tts_local.py，暴露 synthesize(text, cfg) -> bytes
   例如 VoxCPM / Kokoro。存在且成功就用它
3. edge-tts 云端免费（没有本地引擎时的降级；偶发连接被拒，重试 2 次）
4. 全失败 → 静默跳过，不影响门禁
```

改过 `/tts-voice` 音色后，预生成片段（默认晓晓）会与配置不匹配 ——
此时自动退回整句合成，不用片段。

## 实现位置

| 文件 | 作用 |
|---|---|
| `tts.py` | 片段/缓存/合成/播放 |
| `longrun_hook.py` | `_say_received()`（开始）、`handle_stop()`（结束）调用 `tts` |
| `scripts/gen_tts_audio.py` | 重新生成 audio/ 片段 |
| `<状态目录>/tts.json` | 配置，按 CLI profile 隔离 |

状态目录 = `<项目根>/.longrun/<profile>/`（profile 一般是 `claude` 或 `codex`）。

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

- `edge-tts`：合成变量（项目名）与预生成片段（仅需联网一次）
- `pygame`：播放 mp3；缺失时退回系统播放器（`Media.SoundPlayer`）

缺依赖**不会让门禁失效**：`longrun_hook.py` 里 `_HAS_TTS` 为 False 时
直接跳过播报，其余逻辑照常。

## 失败策略

**TTS 永远不能影响门禁判定。**

- 合成失败（断网、服务异常）→ 静默放弃，不放行也不拒绝任何写操作
- 播放失败 → 吞掉
- 配置读不到 → 用默认值

## 播放为什么用独立进程

hook 进程在 hook 返回后立刻被宿主回收，后台线程会跟着死，音频被截断。
所以 `speak_parts()` 派生 `DETACHED_PROCESS` 子进程（`tts.py --say-stdin`）
把话说完；`/tts-test` 用 `blocking=True` 同步播放。

## 重新生成片段

```bash
python scripts/gen_tts_audio.py
```

同一个音色 / 语速 / 音调（`zh-CN-XiaoxiaoNeural` / `-5%` / `+0Hz`），
改配置常量要一起改。

## 手动测试

```bash
cd D:/longrun
python -c "import sys; sys.path.insert(0, '.'); import tts; from pathlib import Path; tts.say_received(Path('D:/someproject/.longrun/claude'), False)"
```

或直接发 `/tts-test`。
