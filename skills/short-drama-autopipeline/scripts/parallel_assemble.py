#!/usr/bin/env python3
"""并行增量分镜归一化与零重编码流拷贝拼接工具（Stage 6 加速）。

解决历史装配脚本三大 CPU 瓶颈：
  1. 串行逐镜转码 -> ThreadPoolExecutor 并行归一化 + 每进程线程封顶（防多进程抢核）
  2. 盲目使用软编 libx264 -> 自动探测硬件 H.264 编码器（macOS VideoToolbox / NVENC / QSV / VAAPI）
  3. 归一化后再次整片 libx264 重编码 -> 硬断言参数一致后走 `-c copy` 零重编码拼接（<0.5s 完成且零代际画质损失）
  4. 单镜微调重跑全片 -> 按源信息与剪辑参数签名增量缓存，未改动镜头秒级跳过

用法:
  python3 parallel_assemble.py --manifest timeline.json --out out/final.mp4 \
      [--norm-dir build/norm] [--encoder auto|videotoolbox|nvenc|libx264] [--workers 0] [--reencode]

manifest JSON 示例:
  {
    "width": 1080, "height": 1920, "fps": 24, "audio_rate": 44100,
    "shots": [
      {"id": "S01", "input": "build/shots/S01.mp4", "start": 0.24, "end": 6.48, "gain_db": 0.0}
    ]
  }
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import subprocess as sp
import sys

HW_ENCODER_PRIORITY = (
    ("videotoolbox", "h264_videotoolbox"),
    ("nvenc", "h264_nvenc"),
    ("qsv", "h264_qsv"),
    ("vaapi", "h264_vaapi"),
)


def detect_available_encoders(ffmpeg_bin: str = "ffmpeg") -> set:
    """查询本机 ffmpeg 支持的编码器集合。"""
    proc = sp.run([ffmpeg_bin, "-hide_banner", "-encoders"], capture_output=True, text=True)
    if proc.returncode != 0:
        return set()
    found = set()
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            found.add(parts[1])
    return found


def select_video_encoder(preference: str = "auto", available=None) -> str:
    """选择最合适的 H.264 视频编码器。"""
    avail = available if available is not None else detect_available_encoders()
    pref = (preference or "auto").lower()
    if pref == "libx264":
        return "libx264"
    for alias, codec in HW_ENCODER_PRIORITY:
        if pref in (alias, codec) and codec in avail:
            return codec
    if pref == "auto":
        if sys.platform == "darwin" and "h264_videotoolbox" in avail:
            return "h264_videotoolbox"
        for _alias, codec in HW_ENCODER_PRIORITY:
            if codec in avail:
                return codec
    return "libx264"


def encoder_args(codec: str, threads_per_worker: int, crf: int = 17, hw_bitrate: str = "10M") -> list:
    """为指定编码器构造统一的 H.264 编码参数。"""
    if codec == "h264_videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-b:v", hw_bitrate, "-pix_fmt", "yuv420p", "-profile:v", "high"]
    if codec == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", str(crf), "-pix_fmt", "yuv420p"]
    if codec in ("h264_qsv", "h264_vaapi"):
        return ["-c:v", codec, "-b:v", hw_bitrate, "-pix_fmt", "yuv420p"]
    return [
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", str(crf),
        "-threads", str(max(1, threads_per_worker)),
        "-pix_fmt", "yuv420p",
    ]


def ffprobe_stream_signature(path: str) -> str:
    """返回流的关键归一化签名：WxH|fps|pix_fmt|vcodec|ar|ac。"""
    v_out = sp.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate,pix_fmt,codec_name",
            "-of", "csv=p=0", path,
        ],
        text=True,
    ).strip()
    a_out = sp.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=sample_rate,channels,codec_name",
            "-of", "csv=p=0", path,
        ],
        text=True,
    ).strip()
    return f"v={v_out}|a={a_out}"


def shot_fingerprint(src: str, shot: dict, target: dict, codec: str, crf: int, hw_bitrate: str) -> str:
    st = os.stat(src)
    payload = {
        "src_size": st.st_size,
        "src_mtime_ns": st.st_mtime_ns,
        "shot": {k: shot.get(k) for k in ("start", "end", "gain_db", "audio_extra", "vf_extra")},
        "target": target,
        "codec": codec,
        "crf": crf,
        "hw_bitrate": hw_bitrate,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def normalize_one(
    shot: dict,
    norm_dir: str,
    target: dict,
    codec: str,
    threads_per_worker: int,
    crf: int,
    hw_bitrate: str,
    force: bool = False,
) -> tuple:
    sid = shot["id"]
    src = shot["input"]
    if not os.path.isfile(src):
        raise FileNotFoundError(f"缺少分镜视频：{src}")

    dst = os.path.join(norm_dir, f"{sid}_norm.mp4")
    sig_path = os.path.join(norm_dir, f"{sid}_norm.sig")
    fp = shot_fingerprint(src, shot, target, codec, crf, hw_bitrate)

    if not force and os.path.isfile(dst) and os.path.isfile(sig_path):
        try:
            if open(sig_path, "r", encoding="utf-8").read().strip() == fp:
                return sid, dst, True
        except OSError:
            pass

    w, h, fps, ar = int(target["width"]), int(target["height"]), int(target["fps"]), int(target["audio_rate"])
    ss = shot.get("start")
    end = shot.get("end")
    gain_db = float(shot.get("gain_db", 0.0))
    a_extra = (shot.get("audio_extra") or "").strip()
    if a_extra and not a_extra.endswith(","):
        a_extra += ","
    v_extra = (shot.get("vf_extra") or "").strip()
    if v_extra and not v_extra.endswith(","):
        v_extra += ","

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if ss is not None:
        cmd += ["-ss", f"{float(ss):.3f}"]
    cmd += ["-i", src]
    if end is not None:
        if ss is not None:
            dur = max(0.05, float(end) - float(ss))
            cmd += ["-t", f"{dur:.3f}"]
        else:
            cmd += ["-to", f"{float(end):.3f}"]

    vf = (
        f"{v_extra}scale={w}:{h}:flags=lanczos:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},setsar=1,fps={fps}"
    )
    af = (
        f"{a_extra}volume={gain_db:+.1f}dB,"
        f"alimiter=limit=0.95:level=false:attack=5:release=50,"
        f"aresample={ar},aformat=channel_layouts=stereo"
    )
    cmd += [
        "-vf", vf,
        "-af", af,
        "-video_track_timescale", str(fps * 1000),
    ]
    cmd += encoder_args(codec, threads_per_worker=threads_per_worker, crf=crf, hw_bitrate=hw_bitrate)
    cmd += [
        "-c:a", "aac", "-b:a", "192k", "-ar", str(ar), "-ac", "2",
        "-movflags", "+faststart",
        dst,
    ]
    proc = sp.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"分镜 {sid} 归一化失败：{proc.stderr.strip()[-400:]}")

    with open(sig_path, "w", encoding="utf-8") as fh:
        fh.write(fp + "\n")
    return sid, dst, False


def assemble_manifest(
    manifest: dict,
    out_path: str,
    norm_dir: str,
    encoder_pref: str = "auto",
    workers: int = 0,
    crf: int = 17,
    hw_bitrate: str = "10M",
    force: bool = False,
    reencode: bool = False,
) -> dict:
    shots = manifest.get("shots") or []
    if not shots:
        raise ValueError("manifest.shots 为空")

    target = {
        "width": int(manifest.get("width", 1080)),
        "height": int(manifest.get("height", 1920)),
        "fps": int(manifest.get("fps", 24)),
        "audio_rate": int(manifest.get("audio_rate", 44100)),
    }
    os.makedirs(norm_dir, exist_ok=True)
    out_parent = os.path.dirname(os.path.abspath(out_path))
    if out_parent:
        os.makedirs(out_parent, exist_ok=True)

    codec = select_video_encoder(encoder_pref)
    cpus = os.cpu_count() or 4
    n_workers = workers if workers > 0 else min(4, max(1, cpus // 2), len(shots))
    threads_per_worker = max(1, cpus // max(1, n_workers))

    results = {}
    with ThreadPoolExecutor(max_workers=n_workers) as ex:
        futs = [
            ex.submit(normalize_one, s, norm_dir, target, codec, threads_per_worker, crf, hw_bitrate, force)
            for s in shots
        ]
        for fut in futs:
            sid, dst, cached = fut.result()
            results[sid] = (dst, cached)

    norm_files = [results[s["id"]][0] for s in shots]
    cache_hits = sum(1 for s in shots if results[s["id"]][1])

    # 硬断言全部归一化分镜参数完全一致，保证零重编码拼接安全
    sigs = {ffprobe_stream_signature(p) for p in norm_files}
    if len(sigs) != 1:
        raise AssertionError(f"分镜流参数不一致，拒绝无损拼接：{sigs}")

    concat_list = os.path.join(norm_dir, "concat.txt")
    with open(concat_list, "w", encoding="utf-8") as fh:
        for p in norm_files:
            escaped = os.path.abspath(p).replace("'", "'\\''")
            fh.write(f"file '{escaped}'\n")

    concat_cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", concat_list]
    if reencode:
        concat_cmd += encoder_args(codec, threads_per_worker=cpus, crf=crf, hw_bitrate=hw_bitrate)
        concat_cmd += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out_path]
    else:
        concat_cmd += ["-c", "copy", "-movflags", "+faststart", out_path]

    proc = sp.run(concat_cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"拼接失败：{proc.stderr.strip()[-400:]}")

    return {
        "out": out_path,
        "encoder": codec,
        "workers": n_workers,
        "total_shots": len(shots),
        "cache_hits": cache_hits,
        "stream_copy": not reencode,
        "signature": next(iter(sigs)),
    }


def main():
    ap = argparse.ArgumentParser(description="并行增量分镜归一化与零重编码拼接")
    ap.add_argument("--manifest", required=True, help="分镜时间轴 JSON 路径")
    ap.add_argument("--out", required=True, help="输出成片路径")
    ap.add_argument("--norm-dir", default="build/norm", help="归一化分镜缓存目录")
    ap.add_argument("--encoder", default="auto", choices=["auto", "videotoolbox", "nvenc", "qsv", "vaapi", "libx264"], help="视频编码器")
    ap.add_argument("--workers", type=int, default=0, help="并行归一化进程数（默认自动）")
    ap.add_argument("--crf", type=int, default=17, help="软编 CRF（默认 17）")
    ap.add_argument("--hw-bitrate", default="10M", help="硬编目标码率（默认 10M）")
    ap.add_argument("--force", action="store_true", help="忽略缓存强制全部重归一化")
    ap.add_argument("--reencode", action="store_true", help="拼接阶段强制二次重编码（默认 -c copy 零重编码）")
    args = ap.parse_args()

    with open(args.manifest, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    info = assemble_manifest(
        manifest=manifest,
        out_path=args.out,
        norm_dir=args.norm_dir,
        encoder_pref=args.encoder,
        workers=args.workers,
        crf=args.crf,
        hw_bitrate=args.hw_bitrate,
        force=args.force,
        reencode=args.reencode,
    )
    print(json.dumps(info, ensure_ascii=False))


if __name__ == "__main__":
    main()
