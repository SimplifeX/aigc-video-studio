---
name: ai-mv-film-studio
description: >-
  端到端 AI 电影级音乐 MV 制作与导演级返修工作流：结合无限画布（moss-image 3K 视觉圣经 +
  qwen-image-2.1 同构改图 + minimax-h3 100% 真动态图生视频）与 Remotion（1920×1080 帧级剪辑、
  faster_whisper 逐词卡点、双语动态歌词、粒子氛围、无硬框羽化回闪与原曲 48kHz 直通封装）。
  适用于用户要求「做一支 MV 电影」「按这首歌和创意方案制作完整 MV」「AI 动画/绘本/定格风 MV 成片」
  或对既有 MV 进行分镜精修、连贯性返修与定版验收；纯本地代码零画布 MV 请走 code-mv-studio，
  对白类 AI 短剧请走 short-drama-autopipeline。
version: 2.0.0
updated: 2026-12-22
---

# AI 电影级 MV 制作工作流（无限画布全真动态 × Remotion 精编）

以「视觉圣经锁画风 → 全真动态 H3 视频 → Remotion 帧级音画与双语字效编排 → 双轮导演审片与 420px 小屏复核」产出 `1920×1080 @ 30fps` 完整电影级 MV 成片，统一交付至 `用户可见的统一成片目录（如 `~/Movies/AIGC/<清晰中文项目名>.mp4`）`。

## 一、五阶段里程碑推进（防返工铁律）

1. **阶段 1｜音频与歌词打轴**：分析原曲结构与 BPM；高潮快切句与关键拍点必用内置 `scripts/whisper_word_align.py <audio> --segments <start:end,...> --json` 跑**逐词时间戳**（单次加载模型批量跑多段、通过 `ffmpeg` PCM 管道零临时文件绕开 macOS PyAV `metadata_errors`，并按并行 Agent 数封顶 `cpu_threads`；若遇 OpenMP 双运行时冲突应排查并统一环境中的 `libomp`，不建议盲设 `KMP_DUPLICATE_LIB_OK`）；
2. **阶段 2｜3 张视觉圣经定稿**：先用 `moss-image` 生成 3 张代表不同光色与材质的核心定稿帧，经用户确认后锁定全片画风、角色比例与色温边界；
3. **阶段 3｜高潮真动态样片（~24s）**：**严禁拿静态图 Ken Burns 推拉充当动态样片**。从第一版试看样片起就跑通 `moss-image → minimax-h3 (generateAudio: "false") → Remotion` 全真动态闭环；
4. **阶段 4｜独立高潮版（如 Bridge 45s）→ 全片（3–5min）**：将高潮段分镜数组与字效组件封装为共享模块（如 `BridgeCut.tsx` 导出 `BRIDGE_SHOTS` 供 `FullMV.tsx` 复用），后续返修任何一镜两版自动同步；
5. **阶段 5｜双轮导演审片与定版复查**：按 [`references/continuity-and-qc.md`](./references/continuity-and-qc.md) 执行跨镜连续性修整、420px 手机宽度字幕复核与零越界体检。

## 二、全程生效的 8 条硬规则

1. **实时读渠道模型 ID，严禁写死**：每次开工前先调 `workbench_image_get_config` / `workbench_video_get_config` 获取当前 `moss-image`、`qwen-image-2.1`、`minimax-h3` 模型 ID，并实测 `canvas_get_state` 确认网页连通；
2. **跨镜同一主体变化，必走单参考同构改图**：同一道具/场景/人物在相邻或呼应镜中的状态变化（旧照→新照、暖宴→冷场、牵手→松手、换同款酒杯、统一角色造型），一律以原 3K 节点走 **`qwen-image-2.1` 单参考同构改图**（单参考稳快约 20–35s；双参考偶发上游长时间 `loading` 卡死，遇卡顿立即改单参考 + 精准描述）；
3. **快切蒙太奇必拆多镜硬切 + 第 0 帧即明亮**：如三连切等强节奏段落，必须拆为独立多镜硬切与分拍字幕，并在 H3 动作词中明写 `Starting immediately bright from <Picture 1> with zero black fade-in`；留白/未唱出拍用「3–4 帧刚要亮起 → 1 帧白线收束 → 纯黑寂静」精准掐断；
4. **关键情绪动作演完收尾半秒**：松手、放下酒杯、垂眼反应等决定性动作，提示词须按时间拆写「动作到位 → 手指离开/垂臂/垂眼 → 静默留白 1–1.5s」；已碎裂或变化的道具严禁在下一镜复原，可直接沿用落地段 `startFromSec + zoomCrop` 推近接转场；
5. **像素锁定底图消除 H3 首段脑补**：若同构改图已完美抠白/换色，但 H3 前段误脑补换装或多余光束，可在 Remotion 中用上一镜真实尾帧叠像素锁定降温过渡，再通过 `startFromSec` 切入后段纯净动态；
6. **特效 Z 轴分层与自然触发**：转场上升气泡/雪花等前景粒子层置于歌词层**之下**（仅最终全白溶解/黑场置于歌词之上），严禁粒子遮字；视频内已有自然物理破裂时严禁叠加提前假闪白导致二次触发；
7. **无硬框羽化回闪 & 420px 小屏可读性**：大间奏等回忆倒放片段使用 CSS `radial-gradient` `maskImage` 柔边羽化融入场景（不加硬矩形边框）；交付前必抽 **420px 手机宽度**图核验弱化小字深色径向衬底、避眼/避画中画排版与尾题深色天空落位，并逐句核对中译与画面道具一致；
8. **全片渲染前「零越界 + 音轨 0dB」双硬检**：凡使用 `startFromSec` / `playbackRate`，渲染前必跑校验脚本确保每一镜满足 `startFromSec + (end - start) * playbackRate <= actualDuration`（`ISSUES: 0`）；纯音乐 MV 视频一律 `generateAudio: "false"`，Remotion 直通 48kHz 原曲，导出后用 `ffprobe` + `ffmpeg volumedetect` 核验均值响度误差 `0.0 dB` 并保留片尾黑场余音。
