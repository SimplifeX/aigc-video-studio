#!/usr/bin/env python3
"""Remotion 全片渲染前并行「起播点 + 倍速」零越界体检与渲染参数推荐器。

特性:
  - 对 60+ 镜视频执行去重 + 多线程并行 `ffprobe`（通常 <0.3s 完成，替代串行循环）
  - 校验每一镜满足 `startFromSec + (end - start) * playbackRate <= actualDuration`
  - 可按本机 CPU 核数、内存与并行 Agent 数，输出带硬件加速与安全并发的 Remotion 渲染参数

用法:
  python3 check_durations.py --base <mv-studio-dir> [--files src/components/FullMV.tsx,src/data/shots.ts]
  python3 check_durations.py --recommend-flags --profile draft --parallel-agents 2
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import platform
import re
import subprocess as sp
import sys

SHOT_RE = re.compile(r'\{\s*id:\s*"([^"]+)"([^}]+)\}', re.S)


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
) -> list:
    """按渲染档位（draft/final）与本机算力预算推荐 Remotion CLI 参数。"""
    if cpus <= 0 or ram_gb <= 0:
        d_cpus, d_ram = detect_host_resources()
        cpus = cpus or d_cpus
        ram_gb = ram_gb or d_ram

    agents = max(1, int(parallel_agents))
    # 每个 Chromium 渲染标签+编码管线在 1080p 下约占用 2.5-3.5GB 峰值内存，为系统/浏览器保留 4GB 缓冲
    usable_ram = max(3.5, ram_gb - 4.0)
    ram_cap = max(1, int((usable_ram / 3.0) // agents))
    cpu_cap = max(1, int((cpus * 0.5) // agents))
    concurrency = max(1, min(6, ram_cap, cpu_cap))

    flags = [
        "--codec=h264",
        "--pixel-format=yuv420p",
        "--hardware-acceleration=if-possible",
        f"--concurrency={concurrency}",
    ]
    if profile == "draft":
        flags += [
            "--crf=22",
            "--x264-preset=veryfast",
            "--scale=0.67",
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


def parse_shots(base_dir: str, rel_files: list) -> list:
    """解析 Remotion TS/TSX 文件中的所有分镜条目。"""
    shots = []
    for rel in rel_files:
        fp = os.path.join(base_dir, rel) if not os.path.isabs(rel) else rel
        if not os.path.isfile(fp):
            continue
        txt = open(fp, "r", encoding="utf-8").read()
        for m in SHOT_RE.finditer(txt):
            sid, body = m.group(1), m.group(2)
            vm = re.search(r'video:\s*"([^"]+)"', body)
            sm = re.search(r'start:\s*([0-9.]+)', body)
            em = re.search(r'end:\s*([0-9.]+)', body)
            if not (vm and sm and em):
                continue
            rm = re.search(r'playbackRate:\s*([0-9.]+)', body)
            sfm = re.search(r'startFromSec:\s*([0-9.]+)', body)
            rate = float(rm.group(1)) if rm else 1.0
            sf = float(sfm.group(1)) if sfm else 0.0
            need = sf + (float(em.group(1)) - float(sm.group(1))) * rate
            vp = os.path.join(base_dir, "public", vm.group(1).lstrip("/"))
            shots.append({
                "file": rel,
                "id": sid,
                "video": vm.group(1),
                "path": vp,
                "need": need,
            })
    return shots


def probe_duration(path: str) -> float:
    out = sp.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
        text=True,
    ).strip()
    return float(out)


def check_shots(shots: list, workers: int = 0, tolerance: float = 0.02, probe_fn=probe_duration) -> tuple:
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
                f"OVERRUN {s['file']} {s['id']}: need={s['need']:.3f}s > dur={dur:.3f}s ({s['video']})"
            )
    return issues, len(unique_paths)


def main():
    ap = argparse.ArgumentParser(description="Remotion 并行零越界体检与硬件加速渲染参数推荐")
    ap.add_argument("--base", default="", help="Remotion 工程根目录")
    ap.add_argument(
        "--files",
        default="src/components/FullMV.tsx,src/components/BridgeCut.tsx,src/data/shots.ts",
        help="逗号分隔的相对源码路径",
    )
    ap.add_argument("--workers", type=int, default=0, help="并行 ffprobe 线程数（默认自动）")
    ap.add_argument("--tolerance", type=float, default=0.02, help="越界容差秒数（默认 0.02s）")
    ap.add_argument("--recommend-flags", action="store_true", help="输出推荐的 Remotion CLI 渲染参数")
    ap.add_argument("--profile", choices=["draft", "final"], default="final", help="渲染档位（draft 快速审片 / final 成片）")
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
        )
        print(f"# host={platform.machine()} cpus={cpus} ram={ram_gb}GB profile={args.profile} agents={args.parallel_agents}", file=sys.stderr)
        print(" ".join(flags))
        if not args.base:
            return

    if not args.base:
        raise SystemExit("错误：请传 --base <remotion-dir> 或 --recommend-flags")

    rel_files = [x.strip() for x in args.files.split(",") if x.strip()]
    shots = parse_shots(args.base, rel_files)
    issues, unique_n = check_shots(shots, workers=args.workers, tolerance=args.tolerance)
    for msg in issues:
        print(msg, file=sys.stderr)
    print(f"CHECKED_SHOTS={len(shots)} UNIQUE_VIDEOS={unique_n} TOTAL_DURATION_ISSUES={len(issues)}")
    if issues:
        sys.exit(1)


if __name__ == "__main__":
    main()
