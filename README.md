# aigc-video-studio

端到端 AIGC 视频制作多技能套件与 Antigravity 原生插件（由原 `short-drama-autopipeline` 原地演进升级而来）。

一套仓库覆盖 **3 条互相正交、零规则冲突的视频创作产线**，外层按 Antigravity Plugin 标准统一管理版本与发版，内层保持 3 个独立轻量 Skill 按需精准触发。

- **当前版本**：`2.1.0`（2026-12-28，性能优化与可靠性增强版本）
- **兼容宿主**：Antigravity（原生 Plugin 或独立 Skill）、WorkBuddy、Cursor、Claude Code、Codex 等支持 `SKILL.md` 规范的 Agent 客户端

---

## 一、三大产线与路由矩阵

| 技能名称 | 核心定位 | 技术栈与工作流特征 | 触发示例 |
| :--- | :--- | :--- | :--- |
| **[`short-drama-autopipeline`](./skills/short-drama-autopipeline/SKILL.md)** | **AI 短剧、视频复刻、动作迁移与焦段运镜** | 无限画布（`moss-image` / `qwen-image-2.1` / `minimax-h3` 原生音画 `generateAudio: true`）+ Qwen3-TTS / H3 Ref2VA 音色克隆 + Stage 5.5 导演级 0.5s 同屏自审 + FFmpeg/PIL 装配 | 「复刻这条短剧」「全自动做一集竖屏短剧」「做 20/50/85mm 与运镜演示」「用全能参考换人」 |
| **[`ai-mv-film-studio`](./skills/ai-mv-film-studio/SKILL.md)** | **AI 电影级真动态音乐 MV** | 无限画布（3 张 `moss-image` 3K 视觉圣经 + `qwen` 单参考同构改图 + `minimax-h3` 100% 静音真动态 `generateAudio: false`）+ Remotion 帧级剪辑、双语字效、无硬框羽化回闪、420px 小屏复核与 48kHz 原曲 0dB 直通 | 「按这首歌做一支电影级 AI MV」「做定格/绘本风全真动态 MV」「对 MV 做连贯性返修」 |
| **[`code-mv-studio`](./skills/code-mv-studio/SKILL.md)** | **纯本地代码程序化 MV（零画布）** | 零调用扩散模型：① Remotion 60fps 动效排版 / VibeMotion（多场景空间穿行 + 指数缓动）；② Node.js + Puppeteer + p5.js WEBGL 2.5D 立体绘本（4 进程并发管道直出 FFmpeg + 真双缓冲弯曲翻页 + BPM 防抽搐）+ 画面 OCR 风控 | 「不用画布做 MV」「做一支 60fps VibeMotion」「做立体书/立体绘本 MV」 |

> **为什么拆成 3 个独立 Skill 而非揉成 1 个？**
> 短剧需要 `generateAudio: true` 与声音克隆防抢词；AI 电影 MV 强制 `generateAudio: false` 直通 48kHz 原曲配 Remotion 双语字效；纯代码 MV 完全不碰画布 MCP。拆成 3 个 Skill 既避免规则互相打架，又能利用渐进式披露保持每个主入口仅 33–77 行。

---

## 二、前置环境

| 依赖 | 适用技能 | 检查命令 |
| :--- | :--- | :--- |
| **无限画布 + 平台网关** | `short-drama-autopipeline`、`ai-mv-film-studio` | 打开画布网页并连接 Agent |
| **Node.js 18+** | 画布 MCP（`npx`）、Remotion、Puppeteer/p5.js | `node -v` |
| **FFmpeg / ffprobe** | 全部 3 个技能（封装、响度、裁切、抽帧） | `ffmpeg -version` |
| **Python 3.9+** | `short-drama-autopipeline` 五个辅助脚本、`faster_whisper` 词级打轴 | `python3 -V` |

---

## 三、快速安装

### 方式 1：从 GitHub Release 下载（最简单）

每次 Release 都会自动打包 **4 个压缩包**，按需下载：
- **Antigravity 整套插件包**：下载 `aigc-video-studio-vX.Y.Z.zip`，解压到 `~/.gemini/config/plugins/`（确认 `~/.gemini/config/plugins/aigc-video-studio/plugin.json` 存在）。
- **单技能独立包**（WorkBuddy / Cursor / Claude Code / Codex / Antigravity 单装）：下载对应的 `<skill>-vX.Y.Z.zip`，解压到客户端技能目录（确认 `<技能目录>/<skill>/SKILL.md` 直接可见）。

### 方式 2：从源码仓库一键同步（推荐给维护者）

```bash
git clone https://github.com/SimplifeX/aigc-video-studio.git
cd aigc-video-studio

# 同步为独立全局技能（默认写入 ~/.gemini/config/skills/）
sh ./scripts/install.sh

# 或安装为 Antigravity 统一插件（写入 ~/.gemini/config/plugins/aigc-video-studio/）
sh ./scripts/install.sh --plugin

# 或指定其他客户端技能目录（例如 WorkBuddy）
sh ./scripts/install.sh --target ~/.workbuddy/skills
```

> **避免重复加载提示**：在 Antigravity 中，请二选一（要么用 `skills/` 独立安装，要么用 `plugins/` 整包安装），不要在两处同时放同名技能。

### 方式 3：安装依赖与环境自检（`short-drama-autopipeline`）

```bash
cd skills/short-drama-autopipeline
pip install -r requirements.txt
cp config.example.json config.json
python3 scripts/preflight.py --config config.json
```

运行全仓库校验（YAML 元数据 + 零本机路径泄漏 + 3 技能共 41 项回归单测；已接入 GitHub Actions CI 自动执行）：

```bash
python3 scripts/release_check.py
```

---

## 四、连接无限画布 MCP（前两个技能必做）

**MCP 工具出现在列表里 ≠ 已连上网页画布。** 两步都要完成：

1. **挂载 MCP**：
   ```json
   {
     "mcpServers": {
       "infinite-canvas": {
         "command": "npx",
         "args": ["-y", "@basketikun/canvas-agent@latest", "mcp"]
       }
     }
   }
   ```
   Claude Code / Codex 快捷命令：
   ```bash
   claude mcp add --scope user --transport stdio infinite-canvas -- npx -y @basketikun/canvas-agent@latest mcp
   codex mcp add infinite-canvas -- npx -y @basketikun/canvas-agent@latest mcp
   ```
2. **连接本地桥**：终端运行 `npx -y @basketikun/canvas-agent@latest`，在画布网页右上角点击 **Agent** 填入 `Local URL` 与 `Connect token`，让 Agent 实测调一次 `canvas_get_state` 返回节点列表即算连通。

---

## 五、目录结构

```text
aigc-video-studio/
├── .github/workflows/ci.yml            # GitHub Actions CI（自动运行 release_check.py）
├── plugin.json                         # Antigravity 原生插件清单
├── README.md                           # 套件总览与安装指南
├── CHANGELOG.md                        # SemVer 版本演进记录
├── scripts/
│   ├── install.sh                      # 一键本地安装/同步脚本
│   └── release_check.py                # 发版前自动护栏校验（路径/YAML/多技能单测发现）
└── skills/
    ├── short-drama-autopipeline/       # 技能 1：AI 短剧与视频复刻流水线
    │   ├── SKILL.md
    │   ├── config.example.json
    │   ├── requirements.txt
    │   ├── references/                 # 分镜、H3 参数、焦段与 11 种运镜、自审装配、画布操作、断点续跑
    │   ├── scripts/                    # preflight / canvas_queue_guard / character_check / collect_blobs / parallel_assemble / contact_sheet / f0_check
    │   └── tests/                      # 30 项回归与性能/可靠性测试
    ├── ai-mv-film-studio/              # 技能 2：AI 电影级真动态 MV 工作流
    │   ├── SKILL.md
    │   ├── references/                 # 连续性、60+ 镜调度、硬编双档渲染、越界体检与 420px 复核
    │   ├── scripts/                    # check_durations / whisper_word_align
    │   └── tests/                      # 8 项回归测试
    └── code-mv-studio/                 # 技能 3：零画布纯代码程序化 MV 工作流
        ├── SKILL.md
        ├── references/                 # Remotion 60fps VibeMotion & Puppeteer/p5.js 立体绘本
        ├── scripts/                    # render_p5_parallel.mjs
        └── tests/                      # 3 项回归测试
```

---

## 六、已知边界速查

- **H3 清晰度实测上限约 768p（非真 1080p）**：同首帧 A/B 实测表明，画布 `vquality: "1080"` 实际仅输出 `736×1344`（横 `1344×736`），比 `"720"`（`704×1248` / `1248×704`）仅多 12.6% 像素且锐度几乎持平；日常推荐统一使用 `"720"`，防崩脸靠构图/运镜与 `videoPreset: "final"`。
- **H3 时长遵循 `17k+5` 帧网格（24fps）**：最短档 `4s→4.458s`，`seconds: 15` 溢出至 `15.083s` 越官方上限，贴上限请传 `14`（`14.375s`）。
- **`qwen-image-2.1` 单参考优先**：相邻镜同构改图优先用 1-ref 单参考（20–35s 稳出），双参考若 `loading` 超 4 分钟无字节立即切单参考。
- **FFmpeg 字幕路线自适应**：Homebrew 精简版 `ffmpeg` 不含 `libass`/`drawtext`，`preflight.py` 会自动切至 PIL 透明 PNG `overlay`；如需原生字幕滤镜可另装 `ffmpeg-full`。

---

## 七、致谢与开源项目

本套件基于以下优秀开源项目与社区生态构建，特此致谢：

- **[@basketikun/infinite-canvas](https://github.com/basketikun/infinite-canvas)**（by @basketikun）— 无限画布工作台与 `@basketikun/canvas-agent` MCP 桥接底座。
- **[@MiniMax-AI/MiniMax-H3](https://github.com/MiniMax-AI/MiniMax-H3)** — MiniMax H3 开源音画视频生成模型及官方提示词规范。
- **[Remotion](https://github.com/remotion-dev/remotion)** & **[p5.js](https://github.com/processing/p5.js)** — 程序化视频剪辑、双语动态字效与 2.5D 立体绘本渲染引擎。
- **[ComfyUI](https://github.com/comfyanonymous/ComfyUI)** / **[faster-whisper](https://github.com/SYSTRAN/faster-whisper)** / **[FFmpeg](https://github.com/FFmpeg/FFmpeg)** / **[Pillow](https://github.com/python-pillow/Pillow)** — 推理后端、词级打轴与音视频封装基础设施。
