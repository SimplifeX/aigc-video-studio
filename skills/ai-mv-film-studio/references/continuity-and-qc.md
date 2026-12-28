# 跨镜连续性、画布调度与导演定版质检手册

本手册沉淀自长片 AI 电影级 MV（60+ 真动态 H3 镜头、Remotion 7000+ 帧渲染、三轮审片定版）的实测工程方案与校验脚本模板。

---

## 一、`faster_whisper` 逐词打轴（绕开 macOS PyAV `metadata_errors`）

在部分 macOS Miniconda 环境中，`faster_whisper` 直接传音视频文件路径会触发 PyAV `TypeError: open() got an unexpected keyword argument 'metadata_errors'`。先用 `ffmpeg` 切出 16kHz 单声道 WAV，再以 `numpy.float32` 数组直接传入即可 1 秒稳定出逐词时间戳：

```bash
ffmpeg -y -ss 167.0 -t 4.2 -i public/audio/song.mp3 -ar 16000 -ac 1 /tmp/clip.wav
python3 - <<'PY'
import wave, numpy as np
from faster_whisper import WhisperModel

with wave.open("/tmp/clip.wav") as w:
    audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

model = WhisperModel("base", device="cpu", compute_type="int8")
segs, _ = model.transcribe(audio, word_timestamps=True, language="en")
for s in segs:
    for word in s.words:
        print(f"{167.0 + word.start:7.2f} - {167.0 + word.end:7.2f}: {word.word}")
PY
```

---

## 二、无限画布 60+ 镜批量调度与防翻车规程

1. **图/视双线并行与错峰提交**：
   - 生图与视频队列相互独立，首批 3 镜首帧验过即推入 H3 视频并发队列（并发上限默认 `3`，推荐 **2+1 错峰提交**），边跑视频边预生成后续分镜首帧（每批生图 ≤ `4` 张，避免同毫秒触发导致配置停在 `idle`）；
   - 发现停在 `idle` 的无参考配置节点，用 `canvas_run_generation` 逐一补触；
   - **单参考优先原则**：`qwen-image-2.1` 做同构连续性改图时，优先采用 **1-ref（单参考锚定原 3K 节点 + 精准文字描述）**，20–35s 稳定出图；双参考若长时间 `loading`（>4 分钟无字节）立即切回单参考重提。
2. **断连抢救本地 IndexedDB blob**：
   - 若长程任务中途 `canvas_get_state` 报「当前没有已连接网页」，先扫描浏览器 `IndexedDB/https_<origin>.indexeddb.blob` 中最新写入的大文件，用 `ffprobe` + 首帧拼图抢救已落盘成片，再请用户重连页面补跑剩余镜头，避免重复消耗算力。
3. **收片判真唯一标准**：以 `canvas_get_state` 节点 `metadata.bytes > 0`（图片为 `metadata.images[0].bytes > 0`）为准；入库前必跑 `ffprobe` 校验分辨率与时长，并抽 3×2 动态条肉眼验收。

---

## 三、跨镜连续性与 Remotion 精编实战模式

| 常见审片痛点 | 标准工程解法 |
| :--- | :--- |
| **相邻镜同一物体换样式**（如新旧钱包照、冷暖家宴、首尾酒杯） | 以原 3K 节点走 `qwen-image-2.1` 单参考同构改图（锁定构图/材质/背景光，只改目标状态）；首尾呼应的同一道具镜可直接复用开场原 3K 节点重跑 H3，再通过 `startFromSec` 截取纯净段。 |
| **H3 前 1 秒脑补换装或多余光束**（同构首帧没问题但视频起手变形） | ① 若后段纯净，用上一镜真实尾帧（导出 PNG 放入 `public/images/`）在 Remotion 中叠 0.8–1.0s **像素锁定降温淡出层**，衔接下一镜 `startFromSec` 跳过脑补段；② 极短多余起手光束可直接 `startFromSec: 0.45` 裁掉。 |
| **已碎裂道具在下一镜重新完整** | 删除重拼完整形态的镜头，直接续用碎裂镜的落地后段，在 Remotion 通过 `startFromSec + zoomCrop`（动态 `scale` + `transformOrigin` 锁定碎片落点）推近叠转场。 |
| **大间奏回忆倒放像硬边框画中画** | 移除矩形 `border` / `boxShadow`，对回忆视频容器加柔和羽化遮罩：`maskImage: "radial-gradient(ellipse 64% 62% at 50% 50%, rgba(0,0,0,1) 44%, rgba(0,0,0,0.72) 66%, rgba(0,0,0,0) 94%)"`，按对应房间高度微调 `translateY`。 |
| **前景转场粒子遮挡歌词** | 将 `<BubbleFloodBack />` 拆分为独立组件渲染在 `<LyricLayer />` **下方**；仅将全白溶解/切镜白闪/片尾黑场保留在 `<LyricLayer />` 上方。 |
| **视频内自然破裂与代码白闪重复触发** | 先抽 `fps=3` 序列定位原片真实破裂帧；视频本身已自然炸散时，直接移除人工闪白，保留单次自然破裂。 |

---

## 四、全片渲染前「起播点 + 倍速」并行零越界体检与高能效渲染

在启动 7000+ 帧全片渲染前，直接运行内置并行体检脚本（多线程去重 `ffprobe` 测视频流 `v:0` 真实可播放时长，70 镜 `<0.3s` 完成），确保 **0 镜提前播完定格**（`TOTAL_DURATION_ISSUES=0`）。**正式验收推荐优先传 `--manifest`** 使用工程导出的结构化 JSON 清单；源码扫描模式遇动态表达式（如 `end: 1+1`）将直接报错拦截防漏检：

```bash
# 推荐：正式验收使用工程导出的完整结构化清单
python3 scripts/check_durations.py --base <mv-studio-dir> --manifest shots.json

# 轻量辅助：直接扫描纯字面量 TS/TSX 分镜数组
python3 scripts/check_durations.py --base <mv-studio-dir> \
  --files src/components/FullMV.tsx,src/components/BridgeCut.tsx,src/data/shots.ts
```

### Remotion 双档渲染、硬件加速与多 Agent 内存安全并发

历史多项目渲染表明，全片 1080p 渲染常耗时 215–353 秒；若缺省 `--hardware-acceleration` 与 `--concurrency`，或在 16GB 统一内存主机上多 Agent 同时全并发开跑，极易引发内存抖动与重复算力浪费。请按以下规程执行：

1. **双档位渲染（审片草稿 ≠ 终版成片；硬编禁用 `--crf`）**：
   - 按 Remotion 官方规范，同时传 `--crf` 与 `--hardware-acceleration=if-possible` 会静默回退到软编；**硬件加速模式必须使用 `--video-bitrate`（不传 `--crf`）**，仅在回退软编（`--hardware-acceleration=disable`）时使用 `--crf`：
   - **草稿/高潮段/单镜返修验证（提速 2–3×）**：`--hardware-acceleration=if-possible --video-bitrate=3M --scale=0.5 --image-format=jpeg --jpeg-quality=85 --audio-bitrate=192k`（软编模式改用 `--hardware-acceleration=disable --crf=22 --x264-preset=veryfast`）；
   - **定版交付（1080p）**：`--codec=h264 --pixel-format=yuv420p --hardware-acceleration=if-possible --video-bitrate=10M --image-format=jpeg --jpeg-quality=95 --audio-bitrate=320k`（仅当合成需要透明通道时保留 PNG 中间帧；软编兜底改用 `--hardware-acceleration=disable --crf=18`）。
2. **内存感知并发预算（支持多 Agent 并行）**：
   - 公式：`concurrency = min(6, floor((RAM_GB - 4) / 3 / parallel_agents), floor(CPU_CORES * 0.5 / parallel_agents))`；
   - 以 16GB / 10 核主机为例：单任务设 `--concurrency=4`，双 Agent 并行渲染时各降为 `--concurrency=2`；可直接由脚本生成参数数组传入（注意 macOS 默认 `zsh` 不会对 `$FLAGS` 自动拆词，请使用数组传递）：
     ```bash
     # macOS zsh：
     IFS=' ' read -r -A FLAGS <<< "$(python3 scripts/check_durations.py --recommend-flags --profile final --encoder hardware --parallel-agents 1)"
     npx remotion render src/index.ts FullMV out/full.mp4 "${FLAGS[@]}"

     # Linux/macOS bash：
     IFS=' ' read -r -a FLAGS <<< "$(python3 scripts/check_durations.py --recommend-flags --profile final --encoder hardware --parallel-agents 1)"
     npx remotion render src/index.ts FullMV out/full.mp4 "${FLAGS[@]}"
     ```
3. **多 MV 工程共享 `node_modules`（省去重复装包与 Chromium 冗余）**：
   - 在同一工作区并行制作多支 MV 时，优先使用共享 `pnpm` store 或将新工程 `node_modules` 软链到已初始化的基座工程（`ln -sfn ../<base-mv>/node_modules ./node_modules`），实现秒级初始化并减少数百 MB 磁盘与缓存占用。

---

## 五、导演级定版复查 4 项验收门

导出最终 MP4 后，直接从成片 MP4 抽帧完成以下 4 项核验后再交付：

1. **静音连看同物呼应**：并排对照前后呼应镜头（如旧照 vs 新照、合照切换前 0.1s vs 后 0.2s、放杯近景 vs 回切中景），确认领口、肩线、杯型、液位与站位严丝合缝；
2. **连看核心情感动作链**：逐帧抽检开头、高潮、结尾的关键手部/眼神动作（如牵手→松手→放杯垂臂、求婚垂眼停顿），确保收尾半秒演透不抢切；
3. **正常速度通看尾声连贯**：确认开门→背影门扇状态一致、核心视觉意象（如气泡破裂）只触发一次、片尾黑场完整保留原曲衰减余音；
4. **420px 手机小屏宽度复查**：将敏感弱化小字、画中画/气泡附近末句、片尾片名缩至 `420px` 宽实测，确认无遮眼/无遮主体、浅底不发虚，并核对中译与画面道具（称谓、服饰）完全一致。
