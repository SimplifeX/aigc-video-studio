#!/usr/bin/env python3
"""并行增量分镜归一化与零重编码流拷贝拼接工具（Stage 6 加速）。

解决历史装配脚本四大工程与算力问题：
  1. 串行逐镜转码 -> ThreadPoolExecutor 并行归一化 + 每进程线程封顶（防多进程抢核）
  2. 软编慢或受限环境硬编初始化失败 -> 枚举 + 1 帧真实试编探活硬件 H.264 编码器，失败则整批统一回退 libx264（不混编）
  3. 归一化后再次整片重编码 -> 硬断言流签名一致后走 `-c copy` 零重编码拼接（支持 `--audio-mode pad|drop` 与 `--av-mismatch` 显式策略）
  4. 单镜微调重跑全片 -> 采用**内容寻址缓存文件名**（`<id>_norm_<fp>.mp4`）+ 原子 `os.replace` 发布，彻底消除视频与签名文件错配

用法:
  python3 parallel_assemble.py --manifest timeline.json --out out/final.mp4 \
      [--norm-dir build/norm] [--encoder auto|videotoolbox|nvenc|libx264] \
      [--audio-mode pad|drop] [--av-mismatch error|trim-audio|pad-audio|keep] [--workers 0] [--reencode]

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
import tempfile

HW_ENCODER_PRIORITY = (
    ("videotoolbox", "h264_videotoolbox"),
    ("nvenc", "h264_nvenc"),
    ("qsv", "h264_qsv"),
    ("vaapi", "h264_vaapi"),
)


def detect_available_encoders(ffmpeg_bin: str = "ffmpeg") -> set:
    """查询本机 ffmpeg 枚举出的视频编码器集合。"""
    proc = sp.run([ffmpeg_bin, "-hide_banner", "-encoders"], capture_output=True, text=True)
    if proc.returncode != 0:
        return set()
    found = set()
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            found.add(parts[1])
    return found


def probe_encoder_usable(codec: str, ffmpeg_bin: str = "ffmpeg") -> bool:
    """执行 1 帧空输出试编码，区分“可枚举”与“当前运行环境真实可初始化编码”。"""
    cmd = [
        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.05:r=24",
        "-frames:v", "1",
        "-c:v", codec, "-pix_fmt", "yuv420p",
        "-f", "null", "-",
    ]
    try:
        proc = sp.run(cmd, capture_output=True, text=True)
        return proc.returncode == 0
    except OSError:
        return False


def select_video_encoder(preference: str = "auto", available=None, probe_fn=probe_encoder_usable) -> str:
    """选择整批统一使用的 H.264 视频编码器；auto 模式硬件试编失败时统一回退 libx264。"""
    avail = available if available is not None else detect_available_encoders()
    pref = (preference or "auto").lower()
    if pref == "libx264":
        return "libx264"
    for alias, codec in HW_ENCODER_PRIORITY:
        if pref in (alias, codec):
            if codec in avail and (probe_fn is None or probe_fn(codec)):
                return codec
            raise RuntimeError(f"显式请求的硬件编码器 {codec} 在当前环境不可用或初始化失败")
    if pref == "auto":
        order = []
        if sys.platform == "darwin" and "h264_videotoolbox" in avail:
            order.append("h264_videotoolbox")
        for _alias, codec in HW_ENCODER_PRIORITY:
            if codec in avail and codec not in order:
                order.append(codec)
        for codec in order:
            if probe_fn is None or probe_fn(codec):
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


def ffprobe_has_audio(path: str) -> bool:
    out = sp.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", path,
        ],
        text=True,
    ).strip()
    return bool(out)


def ffprobe_duration(path: str) -> float:
    out = sp.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        text=True,
    ).strip()
    return float(out)


def ffprobe_stream_durations(path: str) -> tuple:
    """返回 (video_dur_or_None, audio_dur_or_None, format_dur)。"""
    raw = sp.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,duration:format=duration",
            "-of", "json", path,
        ],
        text=True,
    )
    info = json.loads(raw)
    v_dur = None
    a_dur = None
    for s in info.get("streams") or []:
        ct = s.get("codec_type")
        d = s.get("duration")
        if d in (None, "", "N/A"):
            continue
        try:
            val = float(d)
        except ValueError:
            continue
        if ct == "video" and v_dur is None:
            v_dur = val
        elif ct == "audio" and a_dur is None:
            a_dur = val
    fmt_raw = (info.get("format") or {}).get("duration")
    fmt_dur = float(fmt_raw) if fmt_raw not in (None, "", "N/A") else (v_dur or a_dur or 0.0)
    return v_dur, a_dur, fmt_dur


def ffprobe_video_frames(path: str) -> int:
    out = sp.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-count_frames", "-show_entries", "stream=nb_read_frames",
            "-of", "csv=p=0", path,
        ],
        text=True,
    ).strip()
    if not out or out == "N/A":
        return 0
    return int(out)


def ffprobe_stream_signature(path: str, expect_audio: bool = True) -> str:
    """返回流的关键归一化签名：WxH|fps|pix_fmt|vcodec（及可选音频流签名），并断言视频流非空。"""
    v_out = sp.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate,pix_fmt,codec_name",
            "-of", "csv=p=0", path,
        ],
        text=True,
    ).strip()
    if not v_out:
        raise AssertionError(f"分镜缺少有效视频流 v:0：{path}")
    if not expect_audio:
        return f"v={v_out}|a=none"
    a_out = sp.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=sample_rate,channels,codec_name",
            "-of", "csv=p=0", path,
        ],
        text=True,
    ).strip()
    if not a_out:
        raise AssertionError(f"分镜缺少预期音频流 a:0：{path}")
    return f"v={v_out}|a={a_out}"


def file_sha256(path: str, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def shot_fingerprint(
    src: str,
    shot: dict,
    target: dict,
    codec: str,
    crf: int,
    hw_bitrate: str,
    audio_mode: str,
    av_mismatch: str,
    av_tolerance: float,
) -> str:
    """包含源绝对路径、源文件完整内容 SHA-256 及全部归一化参数（含 av_tolerance），用于内容寻址缓存命名。"""
    payload = {
        "src_path": os.path.abspath(src),
        "src_sha256": file_sha256(src),
        "shot": {k: shot.get(k) for k in ("start", "end", "gain_db", "audio_extra", "vf_extra")},
        "target": target,
        "codec": codec,
        "crf": crf,
        "hw_bitrate": hw_bitrate,
        "audio_mode": audio_mode,
        "av_mismatch": av_mismatch,
        "av_tolerance": round(float(av_tolerance), 4),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:32]


def normalize_one(
    shot: dict,
    norm_dir: str,
    target: dict,
    codec: str,
    threads_per_worker: int,
    crf: int,
    hw_bitrate: str,
    audio_mode: str = "pad",
    av_mismatch: str = "error",
    av_tolerance: float = 0.25,
    force: bool = False,
    publish_fn=os.replace,
) -> tuple:
    sid = shot["id"]
    src = shot["input"]
    if not os.path.isfile(src):
        raise FileNotFoundError(f"缺少分镜视频：{src}")

    ss = shot.get("start")
    end = shot.get("end")
    ss_val = float(ss) if ss is not None else 0.0
    if ss_val < 0:
        raise ValueError(f"分镜 {sid} 起始时间 start({ss_val}) 不能为负")
    if end is not None and float(end) <= ss_val:
        raise ValueError(f"分镜 {sid} 剪辑区间非法：end({end}) 必须大于 start({ss_val})")

    v_raw, a_raw, fmt_dur = ffprobe_stream_durations(src)
    if v_raw is None or v_raw <= 0:
        raise ValueError(f"分镜 {sid} 缺少有效视频轨或时长异常：{src}")
    if ss_val >= v_raw - 0.01:
        raise ValueError(f"分镜 {sid} 起始时间 start({ss_val:.3f}s) 超出源视频轨时长({v_raw:.3f}s)")
    if end is not None and float(end) > v_raw + 0.05:
        raise ValueError(f"分镜 {sid} 剪辑越界：end({float(end):.3f}s) 超出源视频轨时长({v_raw:.3f}s)")

    has_audio = a_raw is not None or ffprobe_has_audio(src)
    v_avail = max(0.0, v_raw - ss_val)
    a_avail = max(0.0, (a_raw if a_raw is not None else fmt_dur) - ss_val) if has_audio else 0.0

    if end is not None:
        req_dur = float(end) - ss_val
        v_eff = min(v_avail, req_dur)
        a_eff = min(a_avail, req_dur) if has_audio else 0.0
        seg_dur = req_dur
    else:
        v_eff = v_avail
        a_eff = a_avail if has_audio else 0.0
        seg_dur = v_eff

    # 命中缓存前即执行音画时长差检查，确保收紧 av_tolerance 时不会复用旧缓存
    av_delta = abs(v_eff - a_eff) if (audio_mode == "pad" and has_audio) else 0.0
    if audio_mode == "pad" and has_audio and av_delta > av_tolerance and av_mismatch == "error":
        raise ValueError(
            f"分镜 {sid} 音视频时长不一致（视频={v_eff:.3f}s，音频={a_eff:.3f}s，差值={av_delta:.3f}s > {av_tolerance:.2f}s），"
            "直接拼接会在切点停帧。请显式指定 --av-mismatch trim-audio（按视频裁音）/ pad-audio（短音频补静音）/ keep（保留原轨）。"
        )

    fp = shot_fingerprint(src, shot, target, codec, crf, hw_bitrate, audio_mode, av_mismatch, av_tolerance)
    # 以内容签名命名缓存产物：单次原子 os.replace 即发布，从结构上杜绝视频与签名文件错配
    dst = os.path.join(norm_dir, f"{sid}_norm_{fp[:16]}.mp4")
    if not force and os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return sid, dst, True, seg_dur

    w, h, fps, ar = int(target["width"]), int(target["height"]), int(target["fps"]), int(target["audio_rate"])
    gain_db = float(shot.get("gain_db", 0.0))
    a_extra = (shot.get("audio_extra") or "").strip()
    if a_extra and not a_extra.endswith(","):
        a_extra += ","
    v_extra = (shot.get("vf_extra") or "").strip()
    if v_extra and not v_extra.endswith(","):
        v_extra += ","

    vf = (
        f"{v_extra}scale={w}:{h}:flags=lanczos:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},setsar=1,fps={fps}"
    )

    fd, tmp_dst = tempfile.mkstemp(dir=norm_dir, prefix=f".{sid}_norm_", suffix=".mp4")
    os.close(fd)
    try:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if ss is not None:
            cmd += ["-ss", f"{ss_val:.3f}"]
        cmd += ["-i", src]

        if audio_mode == "pad" and not has_audio:
            cmd += [
                "-f", "lavfi", "-t", f"{seg_dur:.3f}",
                "-i", f"anullsrc=channel_layout=stereo:sample_rate={ar}",
            ]

        if end is not None:
            cmd += ["-t", f"{seg_dur:.3f}"]

        cmd += ["-map", "0:v:0", "-vf", vf, "-video_track_timescale", str(fps * 1000)]
        cmd += encoder_args(codec, threads_per_worker=threads_per_worker, crf=crf, hw_bitrate=hw_bitrate)

        if audio_mode == "drop":
            cmd += ["-an"]
        elif has_audio:
            af_parts = [
                f"{a_extra}volume={gain_db:+.1f}dB",
                "alimiter=limit=0.95:level=false:attack=5:release=50",
                f"aresample={ar}",
                "aformat=channel_layouts=stereo",
            ]
            if av_mismatch == "pad-audio" and a_eff < v_eff:
                af_parts.append("apad")
                af_parts.append(f"atrim=0:{v_eff:.3f}")
            elif av_mismatch == "trim-audio" and a_eff > v_eff:
                af_parts.append(f"atrim=0:{v_eff:.3f}")
            cmd += ["-map", "0:a:0", "-af", ",".join(af_parts), "-c:a", "aac", "-b:a", "192k", "-ar", str(ar), "-ac", "2"]
        else:
            cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-ar", str(ar), "-ac", "2", "-shortest"]

        cmd += ["-movflags", "+faststart", tmp_dst]
        proc = sp.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"分镜 {sid} 归一化失败：{proc.stderr.strip()[-400:]}")

        if ffprobe_video_frames(tmp_dst) < 1:
            raise RuntimeError(f"分镜 {sid} 归一化产物无有效视频帧，拒绝发布")

        publish_fn(tmp_dst, dst)
    except BaseException:
        if os.path.exists(tmp_dst):
            try:
                os.unlink(tmp_dst)
            except OSError:
                pass
        raise

    return sid, dst, False, seg_dur


def assemble_manifest(
    manifest: dict,
    out_path: str,
    norm_dir: str,
    encoder_pref: str = "auto",
    audio_mode: str = "pad",
    av_mismatch: str = "error",
    av_tolerance: float = 0.25,
    workers: int = 0,
    crf: int = 17,
    hw_bitrate: str = "10M",
    force: bool = False,
    reencode: bool = False,
    probe_fn=probe_encoder_usable,
    publish_fn=os.replace,
) -> dict:
    shots = manifest.get("shots") or []
    if not shots:
        raise ValueError("manifest.shots 为空")

    seen_ids = set()
    for s in shots:
        sid = str(s.get("id") or "").strip()
        if not sid:
            raise ValueError("存在缺少 id 的分镜条目")
        if sid in seen_ids:
            raise ValueError(f"检测到重复镜号 id='{sid}'，请确保每个分镜拥有唯一 id")
        seen_ids.add(sid)

    if audio_mode not in ("pad", "drop"):
        raise ValueError(f"无效 audio_mode：{audio_mode}（仅支持 pad 或 drop）")
    if av_mismatch not in ("error", "trim-audio", "pad-audio", "keep"):
        raise ValueError(f"无效 av_mismatch：{av_mismatch}（仅支持 error/trim-audio/pad-audio/keep）")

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

    codec = select_video_encoder(encoder_pref, probe_fn=probe_fn)
    cpus = os.cpu_count() or 4
    n_workers = workers if workers > 0 else min(4, max(1, cpus // 2), len(shots))
    threads_per_worker = max(1, cpus // max(1, n_workers))

    results = {}
    with ThreadPoolExecutor(max_workers=n_workers) as ex:
        futs = [
            ex.submit(
                normalize_one,
                s, norm_dir, target, codec, threads_per_worker, crf, hw_bitrate,
                audio_mode, av_mismatch, av_tolerance, force, publish_fn,
            )
            for s in shots
        ]
        for fut in futs:
            sid, dst, cached, seg_dur = fut.result()
            results[sid] = (dst, cached, seg_dur)

    norm_files = [results[s["id"]][0] for s in shots]
    cache_hits = sum(1 for s in shots if results[s["id"]][1])
    expected_total_dur = sum(results[s["id"]][2] for s in shots)

    expect_audio = audio_mode != "drop"
    sigs = {ffprobe_stream_signature(p, expect_audio=expect_audio) for p in norm_files}
    if not reencode and len(sigs) != 1:
        raise AssertionError(f"分镜流参数不一致，拒绝无损拼接：{sigs}")

    concat_list = os.path.join(norm_dir, "concat.txt")
    with open(concat_list, "w", encoding="utf-8") as fh:
        for p in norm_files:
            escaped = os.path.abspath(p).replace("'", "'\\''")
            fh.write(f"file '{escaped}'\n")

    fd, tmp_out = tempfile.mkstemp(dir=out_parent or ".", prefix=".final_", suffix=".mp4")
    os.close(fd)
    try:
        concat_cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", concat_list]
        if reencode:
            concat_cmd += encoder_args(codec, threads_per_worker=cpus, crf=crf, hw_bitrate=hw_bitrate)
            if expect_audio:
                concat_cmd += ["-c:a", "aac", "-b:a", "192k"]
            else:
                concat_cmd += ["-an"]
            concat_cmd += ["-movflags", "+faststart", tmp_out]
        else:
            concat_cmd += ["-c", "copy", "-movflags", "+faststart", tmp_out]

        proc = sp.run(concat_cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"拼接失败：{proc.stderr.strip()[-400:]}")

        # 发布前最终验收：必须含可解码视频帧且视频总时长符合剪辑计划，否则保留上一次有效成片
        out_frames = ffprobe_video_frames(tmp_out)
        if out_frames < 1:
            raise RuntimeError("成片缺少可解码视频帧，拒绝发布并保留旧成片")
        out_v_dur, _out_a_dur, out_fmt_dur = ffprobe_stream_durations(tmp_out)
        dur_check = out_v_dur if out_v_dur is not None else out_fmt_dur
        dur_tol = max(0.25, 0.08 * len(shots))
        if abs(dur_check - expected_total_dur) > dur_tol:
            raise RuntimeError(
                f"成片视频总时长({dur_check:.3f}s)偏离剪辑计划({expected_total_dur:.3f}s，容差 ±{dur_tol:.2f}s)，拒绝发布并保留旧成片"
            )

        os.replace(tmp_out, out_path)
    except BaseException:
        if os.path.exists(tmp_out):
            try:
                os.unlink(tmp_out)
            except OSError:
                pass
        raise

    return {
        "out": out_path,
        "encoder": codec,
        "audio_mode": audio_mode,
        "av_mismatch": av_mismatch,
        "workers": n_workers,
        "total_shots": len(shots),
        "cache_hits": cache_hits,
        "stream_copy": not reencode,
        "duration_sec": round(ffprobe_duration(out_path), 3),
        "signature": next(iter(sigs)),
    }


def main():
    ap = argparse.ArgumentParser(description="并行增量分镜归一化与零重编码拼接")
    ap.add_argument("--manifest", required=True, help="分镜时间轴 JSON 路径")
    ap.add_argument("--out", required=True, help="输出成片路径")
    ap.add_argument("--norm-dir", default="build/norm", help="归一化分镜缓存目录")
    ap.add_argument("--encoder", default="auto", choices=["auto", "videotoolbox", "nvenc", "qsv", "vaapi", "libx264"], help="视频编码器")
    ap.add_argument("--audio-mode", default="pad", choices=["pad", "drop"], help="音轨策略：pad（无声镜补静音轨，默认）/ drop（全片统一弃音）")
    ap.add_argument(
        "--av-mismatch",
        default="error",
        choices=["error", "trim-audio", "pad-audio", "keep"],
        help="单镜音画时长明显不一致时的处理策略（默认 error 报错防停帧或误裁对白）",
    )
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
        audio_mode=args.audio_mode,
        av_mismatch=args.av_mismatch,
        workers=args.workers,
        crf=args.crf,
        hw_bitrate=args.hw_bitrate,
        force=args.force,
        reencode=args.reencode,
    )
    print(json.dumps(info, ensure_ascii=False))


if __name__ == "__main__":
    main()
