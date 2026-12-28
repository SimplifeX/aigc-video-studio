#!/usr/bin/env python3
"""Remotion 全片渲染前并行「起播点 + 倍速」零越界体检与渲染参数推荐器。

特性:
  - 支持结构化 JSON 清单（--manifest）与 TS/TSX 分镜源码（兼容单/双引号）
  - 默认拒绝零镜头与残缺分镜条目，杜绝因语法漏匹配导致的假通过
  - 对 60+ 镜视频执行去重 + 多线程并行 `ffprobe`，以**视频轨（v:0）真实可播放时长**判断越界（不被更长音轨误导）
  - 按本机 CPU 核数、内存与并行 Agent 数输出 Remotion 渲染参数：
    * 硬件加速模式（默认）：`--hardware-acceleration=if-possible` + `--video-bitrate`（按 Remotion 官方文档不传 `--crf`，防静默回退软编）
    * 软件编码模式（`--encoder software`）：`--hardware-acceleration=disable` + `--crf`

用法:
  python3 check_durations.py --base <mv-studio-dir> [--files src/components/FullMV.tsx,src/data/shots.ts]
  python3 check_durations.py --base <mv-studio-dir> --manifest shots.json
  python3 check_durations.py --recommend-flags --profile final --encoder hardware --parallel-agents 1
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import platform
import re
import subprocess as sp
import sys

STRICT_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")
STRICT_STR_RE = re.compile(r"""^(['"`])((?:\\.|(?!\1).)*)\1$""", re.S)


def _strip_js_comments(text: str) -> str:
    """移除 JS/TS 单行与多行注释，同时保留引号字符串内容。"""
    out = []
    i, n = 0, len(text)
    in_str = None
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _iter_js_object_literals(text: str):
    """按花括号深度扫描 JS/TS 对象字面量（支持内部嵌套 style:{...} 等子对象）。"""
    cleaned = _strip_js_comments(text)
    i, n = 0, len(cleaned)
    while i < n:
        ch = cleaned[i]
        if ch in ("'", '"', "`"):
            q = ch
            i += 1
            while i < n:
                if cleaned[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if cleaned[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            start = i
            depth = 1
            i += 1
            in_str = None
            while i < n and depth > 0:
                c = cleaned[i]
                if in_str:
                    if c == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if c == in_str:
                        in_str = None
                else:
                    if c in ("'", '"', "`"):
                        in_str = c
                    elif c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                i += 1
            if depth == 0:
                obj_txt = cleaned[start:i]
                yield obj_txt
                # 若外层对象内部还包含数组/子对象，继续递归扫描内部以便找到嵌套定义中的分镜对象
                if "video" in obj_txt:
                    inner = obj_txt[1:-1]
                    if "{" in inner and re.search(r"\bvideo\s*:", inner):
                        # 仅当当前顶层本身不含顶层 video 键时才继续深入子对象
                        top_props = _parse_top_level_props(inner)
                        if "video" not in top_props:
                            yield from _iter_js_object_literals(inner)
            continue
        i += 1


def _parse_top_level_props(inner: str) -> dict:
    """拆分对象字面量顶层 key: value 对（忽略嵌套 {}/[]/() 内的逗号与冒号）。"""
    props = {}
    parts = []
    cur = []
    depth_b = depth_p = depth_k = 0
    in_str = None
    i, n = 0, len(inner)
    while i < n:
        c = inner[i]
        if in_str:
            cur.append(c)
            if c == "\\" and i + 1 < n:
                cur.append(inner[i + 1])
                i += 2
                continue
            if c == in_str:
                in_str = None
            i += 1
            continue
        if c in ("'", '"', "`"):
            in_str = c
            cur.append(c)
        elif c == "{":
            depth_b += 1
            cur.append(c)
        elif c == "}":
            depth_b = max(0, depth_b - 1)
            cur.append(c)
        elif c == "[":
            depth_k += 1
            cur.append(c)
        elif c == "]":
            depth_k = max(0, depth_k - 1)
            cur.append(c)
        elif c == "(":
            depth_p += 1
            cur.append(c)
        elif c == ")":
            depth_p = max(0, depth_p - 1)
            cur.append(c)
        elif c == "," and depth_b == 0 and depth_k == 0 and depth_p == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    if cur:
        tail = "".join(cur).strip()
        if tail:
            parts.append(tail)

    for part in parts:
        # 仅在顶层找第一个冒号
        colon_idx = -1
        in_s = None
        for idx, ch in enumerate(part):
            if in_s:
                if ch == "\\" and idx + 1 < len(part):
                    continue
                if ch == in_s:
                    in_s = None
            elif ch in ("'", '"', "`"):
                in_s = ch
            elif ch == ":":
                colon_idx = idx
                break
        if colon_idx <= 0:
            continue
        raw_k = part[:colon_idx].strip().strip("'\"")
        raw_v = part[colon_idx + 1:].strip()
        if raw_k:
            props[raw_k] = raw_v
    return props


def _validate_shot_timing(source_label: str, sid: str, start: float, end: float, rate: float, sf: float):
    """校验时间区间与倍速合法性：end > start、playbackRate > 0、startFromSec >= 0。"""
    if end <= start:
        return f"INVALID_RANGE {source_label} {sid}: end({end}) 必须大于 start({start})"
    if rate <= 0:
        return f"INVALID_RATE {source_label} {sid}: playbackRate({rate}) 必须大于 0"
    if sf < 0:
        return f"INVALID_START_FROM {source_label} {sid}: startFromSec({sf}) 不能为负"
    return None


def detect_host_resources() -> tuple:
    """探测本机逻辑 CPU 核数与物理内存（GB）。"""
    cpus = os.cpu_count() or 4
    ram_gb = 16.0
    try:
        if sys.platform == "darwin":
            out = sp.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()
            ram_gb = int(out) / (1024 ** 3)
        elif os.path.isfile("/proc/meminfo"):
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        ram_gb = int(line.split()[1]) / (1024 ** 2)
                        break
    except Exception:
        pass
    return cpus, round(ram_gb, 1)


def recommend_remotion_flags(
    profile: str = "final",
    parallel_agents: int = 1,
    cpus: int = 0,
    ram_gb: float = 0.0,
    has_alpha: bool = False,
    encoder: str = "hardware",
) -> list:
    """按渲染档位（draft/final）、编码模式（hardware/software）与本机算力预算推荐 Remotion CLI 参数。

    注意：按 Remotion 官方说明，同时指定 `--crf` 与 `--hardware-acceleration=if-possible`
    会回退到软件编码。因此硬件模式使用 `--video-bitrate`，软件模式使用 `--crf`。
    """
    if cpus <= 0 or ram_gb <= 0:
        d_cpus, d_ram = detect_host_resources()
        cpus = cpus or d_cpus
        ram_gb = ram_gb or d_ram

    agents = max(1, int(parallel_agents))
    usable_ram = max(3.5, ram_gb - 4.0)
    ram_cap = max(1, int((usable_ram / 3.0) // agents))
    cpu_cap = max(1, int((cpus * 0.5) // agents))
    concurrency = max(1, min(6, ram_cap, cpu_cap))

    use_hw = (encoder or "hardware").lower() != "software"
    flags = [
        "--codec=h264",
        "--pixel-format=yuv420p",
        f"--concurrency={concurrency}",
    ]

    if use_hw:
        flags.append("--hardware-acceleration=if-possible")
        if profile == "draft":
            flags += [
                "--video-bitrate=3M",
                "--scale=0.5",
                "--image-format=jpeg",
                "--jpeg-quality=85",
                "--audio-bitrate=192k",
            ]
        else:
            flags += [
                "--video-bitrate=10M",
                "--audio-bitrate=320k",
            ]
            if not has_alpha:
                flags += ["--image-format=jpeg", "--jpeg-quality=95"]
    else:
        flags.append("--hardware-acceleration=disable")
        if profile == "draft":
            flags += [
                "--crf=22",
                "--x264-preset=veryfast",
                "--scale=0.5",
                "--image-format=jpeg",
                "--jpeg-quality=85",
                "--audio-bitrate=192k",
            ]
        else:
            flags += [
                "--crf=18",
                "--audio-bitrate=320k",
            ]
            if not has_alpha:
                flags += ["--image-format=jpeg", "--jpeg-quality=95"]
    return flags


def parse_manifest(base_dir: str, manifest_path: str) -> tuple:
    """从结构化 JSON 清单读取分镜条目（支持顶层列表或 {'shots': [...]}），返回 (shots, parse_errors)。"""
    with open(manifest_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    raw_shots = data.get("shots") if isinstance(data, dict) else data
    if not isinstance(raw_shots, list):
        return [], [f"INVALID_MANIFEST {manifest_path}: 需为数组或包含 'shots' 数组的对象"]

    shots = []
    errors = []
    for idx, item in enumerate(raw_shots):
        if not isinstance(item, dict):
            errors.append(f"INCOMPLETE_SHOT {manifest_path}#{idx}: 非对象条目")
            continue
        sid = item.get("id")
        vid = item.get("video")
        start = item.get("start")
        end = item.get("end")
        if not sid or not vid or start is None or end is None:
            errors.append(f"INCOMPLETE_SHOT {manifest_path}#{idx}: 缺少 id/video/start/end 必填字段")
            continue
        try:
            start_f = float(start)
            end_f = float(end)
            rate_f = float(item.get("playbackRate", 1.0))
            sf_f = float(item.get("startFromSec", 0.0))
        except (TypeError, ValueError):
            errors.append(f"INVALID_NUMBER {manifest_path} {sid}: start/end/playbackRate/startFromSec 必须为数值")
            continue
        timing_err = _validate_shot_timing(manifest_path, str(sid), start_f, end_f, rate_f, sf_f)
        if timing_err:
            errors.append(timing_err)
            continue
        need = sf_f + (end_f - start_f) * rate_f
        vp = vid if os.path.isabs(vid) else os.path.join(base_dir, "public", str(vid).lstrip("/"))
        shots.append({"file": manifest_path, "id": str(sid), "video": str(vid), "path": vp, "need": need})
    return shots, errors


def _parse_literal_str(raw_val: str):
    m = STRICT_STR_RE.match(raw_val.strip())
    return m.group(2) if m else None


def _parse_literal_num(raw_val: str):
    s = raw_val.strip()
    if not STRICT_NUM_RE.match(s):
        return None
    return float(s)


def parse_shots(base_dir: str, rel_files: list, explicit_files: bool = False) -> tuple:
    """解析 Remotion TS/TSX 文件中的分镜对象（支持嵌套子对象；遇动态表达式直接报错引导改用 --manifest）。"""
    shots = []
    errors = []
    for rel in rel_files:
        fp = rel if os.path.isabs(rel) else os.path.join(base_dir, rel)
        if not os.path.isfile(fp):
            if explicit_files:
                errors.append(f"MISSING_SOURCE {rel}: 文件不存在 ({fp})")
            continue
        with open(fp, "r", encoding="utf-8") as fh:
            txt = fh.read()
        for obj_txt in _iter_js_object_literals(txt):
            props = _parse_top_level_props(obj_txt[1:-1])
            if "video" not in props:
                continue
            vid = _parse_literal_str(props["video"])
            if vid is None:
                errors.append(
                    f"UNPARSEABLE_EXPR {rel}: video={props['video']} 含非字面量表达式，请改用 --manifest 传入工程导出清单"
                )
                continue
            sid = _parse_literal_str(props["id"]) if "id" in props else None
            if not sid or "start" not in props or "end" not in props:
                errors.append(f"INCOMPLETE_SHOT {rel} {sid or vid}: 含有 video 字段但缺少合法字面量 id/start/end")
                continue

            start_f = _parse_literal_num(props["start"])
            end_f = _parse_literal_num(props["end"])
            if start_f is None or end_f is None:
                errors.append(
                    f"UNPARSEABLE_EXPR {rel} {sid}: start={props['start']} / end={props['end']} 含表达式或变量，请改用 --manifest"
                )
                continue

            rate_f = 1.0
            if "playbackRate" in props:
                rate_f = _parse_literal_num(props["playbackRate"])
                if rate_f is None:
                    errors.append(
                        f"UNPARSEABLE_EXPR {rel} {sid}: playbackRate={props['playbackRate']} 含表达式或变量，请改用 --manifest"
                    )
                    continue

            sf_f = 0.0
            if "startFromSec" in props:
                sf_f = _parse_literal_num(props["startFromSec"])
                if sf_f is None:
                    errors.append(
                        f"UNPARSEABLE_EXPR {rel} {sid}: startFromSec={props['startFromSec']} 含表达式或变量，请改用 --manifest"
                    )
                    continue

            timing_err = _validate_shot_timing(rel, sid, start_f, end_f, rate_f, sf_f)
            if timing_err:
                errors.append(timing_err)
                continue

            need = sf_f + (end_f - start_f) * rate_f
            vp = os.path.join(base_dir, "public", vid.lstrip("/"))
            shots.append({
                "file": rel,
                "id": sid,
                "video": vid,
                "path": vp,
                "need": need,
            })
    return shots, errors


def _parse_rate(rate_str: str) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        d = float(den)
        return float(num) / d if d > 0 else 0.0
    return float(rate_str)


def probe_video_duration(path: str) -> float:
    """探测视频流（v:0）的真实可播放时长，不被更长的音频轨或容器总时长误导。"""
    raw = sp.check_output(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=duration,nb_frames,avg_frame_rate,r_frame_rate:format=duration",
            "-of", "json", path,
        ],
        text=True,
    )
    info = json.loads(raw)
    streams = info.get("streams") or []
    if not streams:
        raise ValueError(f"未找到视频流 v:0: {path}")
    v0 = streams[0]

    v_dur = None
    raw_sd = v0.get("duration")
    if raw_sd not in (None, "", "N/A"):
        try:
            val = float(raw_sd)
            if val > 0:
                v_dur = val
        except ValueError:
            pass

    if v_dur is None:
        nb = v0.get("nb_frames")
        fps = _parse_rate(v0.get("avg_frame_rate") or v0.get("r_frame_rate") or "")
        if nb not in (None, "", "N/A") and fps > 0:
            v_dur = int(nb) / fps

    if v_dur is None:
        # 兜底：数帧计算视频轨真实时长
        cnt_raw = sp.check_output(
            [
                "ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
                "-show_entries", "stream=nb_read_frames,avg_frame_rate,r_frame_rate",
                "-of", "json", path,
            ],
            text=True,
        )
        cnt_streams = (json.loads(cnt_raw).get("streams") or [{}])[0]
        fps = _parse_rate(cnt_streams.get("avg_frame_rate") or cnt_streams.get("r_frame_rate") or "")
        nb_read = cnt_streams.get("nb_read_frames")
        if nb_read not in (None, "", "N/A") and fps > 0:
            v_dur = int(nb_read) / fps

    if v_dur is None:
        fmt_dur = (info.get("format") or {}).get("duration")
        if fmt_dur not in (None, "", "N/A"):
            v_dur = float(fmt_dur)

    if v_dur is None or v_dur <= 0:
        raise ValueError(f"无法确定视频流时长: {path}")
    return float(v_dur)


def check_shots(shots: list, workers: int = 0, tolerance: float = 0.02, probe_fn=probe_video_duration) -> tuple:
    """对唯一视频路径并发去重 probe，再校验全部镜头越界情况。"""
    unique_paths = sorted({s["path"] for s in shots if os.path.isfile(s["path"])})
    max_workers = workers if workers > 0 else min(8, max(1, os.cpu_count() or 4))

    durations = {}
    probe_errors = {}
    if unique_paths:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(unique_paths))) as ex:
            futs = {ex.submit(probe_fn, p): p for p in unique_paths}
            for fut, p in futs.items():
                try:
                    durations[p] = fut.result()
                except Exception as exc:
                    probe_errors[p] = str(exc)

    issues = []
    for s in shots:
        p = s["path"]
        if not os.path.isfile(p):
            issues.append(f"MISSING {s['file']} {s['id']}: {p}")
            continue
        if p in probe_errors:
            issues.append(f"PROBE_ERR {s['file']} {s['id']}: {probe_errors[p]}")
            continue
        dur = durations[p]
        if s["need"] > dur + tolerance:
            issues.append(
                f"OVERRUN {s['file']} {s['id']}: need={s['need']:.3f}s > video_dur={dur:.3f}s ({s['video']})"
            )
    return issues, len(unique_paths)


def main():
    ap = argparse.ArgumentParser(description="Remotion 并行零越界体检与硬件加速渲染参数推荐")
    ap.add_argument("--base", default="", help="Remotion 工程根目录")
    ap.add_argument(
        "--files",
        default="",
        help="逗号分隔的相对源码路径（留空默认扫描 FullMV.tsx/BridgeCut.tsx/shots.ts）",
    )
    ap.add_argument("--manifest", default="", help="可选结构化 JSON 分镜清单路径（优先于 TS 正则解析）")
    ap.add_argument("--workers", type=int, default=0, help="并行 ffprobe 线程数（默认自动）")
    ap.add_argument("--tolerance", type=float, default=0.02, help="越界容差秒数（默认 0.02s）")
    ap.add_argument("--allow-empty", action="store_true", help="显式允许零镜头通过（默认拒绝零镜头防假通过）")
    ap.add_argument("--recommend-flags", action="store_true", help="输出推荐的 Remotion CLI 渲染参数")
    ap.add_argument("--profile", choices=["draft", "final"], default="final", help="渲染档位（draft 快速审片 / final 成片）")
    ap.add_argument("--encoder", choices=["hardware", "software"], default="hardware", help="编码模式：hardware（默认 --video-bitrate）或 software（--crf）")
    ap.add_argument("--parallel-agents", type=int, default=1, help="当前并行执行的 Agent/渲染任务数")
    ap.add_argument("--alpha", action="store_true", help="包含透明通道输出（保持 PNG 中间帧）")
    args = ap.parse_args()

    if args.recommend_flags:
        cpus, ram_gb = detect_host_resources()
        flags = recommend_remotion_flags(
            profile=args.profile,
            parallel_agents=args.parallel_agents,
            cpus=cpus,
            ram_gb=ram_gb,
            has_alpha=args.alpha,
            encoder=args.encoder,
        )
        print(
            f"# host={platform.machine()} cpus={cpus} ram={ram_gb}GB profile={args.profile} "
            f"encoder={args.encoder} agents={args.parallel_agents}",
            file=sys.stderr,
        )
        print(" ".join(flags))
        if not args.base and not args.manifest:
            return

    if not args.base and not args.manifest:
        raise SystemExit("错误：请传 --base <remotion-dir>（或 --manifest）或 --recommend-flags")

    base_dir = args.base or os.path.dirname(os.path.abspath(args.manifest))
    if args.manifest:
        shots, parse_errors = parse_manifest(base_dir, args.manifest)
    else:
        explicit = bool(args.files.strip())
        rel_files = (
            [x.strip() for x in args.files.split(",") if x.strip()]
            if explicit
            else ["src/components/FullMV.tsx", "src/components/BridgeCut.tsx", "src/data/shots.ts"]
        )
        shots, parse_errors = parse_shots(base_dir, rel_files, explicit_files=explicit)

    issues, unique_n = check_shots(shots, workers=args.workers, tolerance=args.tolerance)
    all_issues = list(parse_errors) + list(issues)
    if len(shots) == 0 and not args.allow_empty:
        all_issues.append("EMPTY_SHOTS: 未解析到任何镜头条目（如需空清单通过请显式传 --allow-empty）")

    for msg in all_issues:
        print(msg, file=sys.stderr)
    print(f"CHECKED_SHOTS={len(shots)} UNIQUE_VIDEOS={unique_n} TOTAL_DURATION_ISSUES={len(all_issues)}")
    if all_issues:
        sys.exit(1)


if __name__ == "__main__":
    main()
