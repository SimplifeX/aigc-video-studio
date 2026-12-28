#!/usr/bin/env python3
"""高能效、防 macOS OpenMP 崩溃的 faster_whisper 逐词打轴工具。

解决历史 MV 制作会话中的三大痛点：
  1. macOS OpenMP 冲突触发 exit 134 (SIGABRT) / 139 (SIGSEGV) -> 在导入数值库前自动注入安全线程与 OpenMP 护栏；
  2. 多段打轴反复加载模型 & 全核抢占 CPU -> 单次加载模型批量跑多段 `--segments`，并按 `--parallel-agents` 封顶 `cpu_threads`；
  3. macOS PyAV `metadata_errors` 与临时 WAV 落盘 -> 直接通过 ffmpeg stdout 管道读取 16kHz 单声道 PCM float32，并默认开启 `vad_filter=True` 跳过纯间奏静音段。

用法:
  python3 whisper_word_align.py song.flac --segments 0:45,167:172 --language en --json
  python3 whisper_word_align.py song.mp3 --model base --parallel-agents 2 --out words.json
"""
import argparse
import json
import os
import subprocess as sp
import sys


def compute_cpu_threads(explicit: int = 0, parallel_agents: int = 1, cpus: int = 0) -> int:
    """按主机 CPU 核数与并行 Agent 数封顶 CTranslate2 / OpenMP 线程数。"""
    if explicit and explicit > 0:
        return int(explicit)
    total = cpus if cpus > 0 else (os.cpu_count() or 4)
    agents = max(1, int(parallel_agents))
    return max(1, min(4, int((total * 0.5) // agents) or 1))


def configure_runtime_env(cpu_threads: int) -> dict:
    """设置 OpenMP / BLAS / Tokenizer 线程护栏，防止 macOS libomp 冲突段错误与多 Agent 抢核。"""
    t = str(max(1, int(cpu_threads)))
    updates = {
        "OMP_NUM_THREADS": t,
        "OPENBLAS_NUM_THREADS": t,
        "MKL_NUM_THREADS": t,
        "VECLIB_MAXIMUM_THREADS": t,
        "TOKENIZERS_PARALLELISM": "false",
    }
    if sys.platform == "darwin":
        updates["KMP_DUPLICATE_LIB_OK"] = "TRUE"
    for k, v in updates.items():
        os.environ.setdefault(k, v)
    return updates


def parse_segments(seg_str: str) -> list:
    """解析逗号分隔的时间段列表，如 '0:45,167.0:171.2' -> [(0.0, 45.0), (167.0, 171.2)]。"""
    if not seg_str or not seg_str.strip():
        return [(0.0, None)]
    out = []
    for raw in seg_str.split(","):
        item = raw.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(f"无效分段格式 '{item}'，应为 start:end（例如 167.0:171.2）")
        a, b = item.split(":", 1)
        start = float(a.strip()) if a.strip() else 0.0
        end = float(b.strip()) if b.strip() else None
        if start < 0:
            raise ValueError(f"分段起点不能为负：{start}")
        if end is not None and end <= start:
            raise ValueError(f"分段终点 ({end}) 必须大于起点 ({start})")
        out.append((start, end))
    return out or [(0.0, None)]


def decode_pcm_pipe(audio_path: str, start: float = 0.0, end=None):
    """通过 ffmpeg 管道直接解码 16kHz 单声道 float32 数组（零临时文件，绕开 PyAV metadata_errors）。"""
    import numpy as np

    cmd = ["ffmpeg", "-v", "error"]
    if start and start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", audio_path]
    if end is not None:
        dur = max(0.05, float(end) - float(start))
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]

    proc = sp.run(cmd, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 解码失败：{proc.stderr.decode('utf-8', errors='ignore').strip()}")
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def main():
    ap = argparse.ArgumentParser(description="防 OpenMP 崩溃、线程封顶的 faster_whisper 批量逐词打轴")
    ap.add_argument("audio", help="音频或视频文件路径")
    ap.add_argument("--segments", default="", help="逗号分隔的起止秒段，如 0:45,167:172（留空跑全曲）")
    ap.add_argument("--model", default="base", help="Whisper 模型名（默认 base）")
    ap.add_argument("--language", default=None, help="语言代码，如 en / zh（留空自动探测）")
    ap.add_argument("--compute-type", default="int8", help="CTranslate2 量化精度（默认 int8）")
    ap.add_argument("--cpu-threads", type=int, default=0, help="CPU 线程上限（默认自动按并行 Agent 封顶）")
    ap.add_argument("--parallel-agents", type=int, default=1, help="当前并行 Agent 数量（用于线程预算切分）")
    ap.add_argument("--no-vad", action="store_true", help="关闭 VAD 静音/间奏跳过（默认开启以省 30%-50% CPU）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出逐词时间戳")
    ap.add_argument("--out", default="", help="可选输出 JSON 文件路径")
    ap.add_argument("--dry-run", action="store_true", help="仅验证参数、分段与线程配置，不加载模型")
    args = ap.parse_args()

    threads = compute_cpu_threads(args.cpu_threads, args.parallel_agents)
    env_applied = configure_runtime_env(threads)
    segments = parse_segments(args.segments)

    plan = {
        "audio": args.audio,
        "model": args.model,
        "compute_type": args.compute_type,
        "cpu_threads": threads,
        "vad_filter": not args.no_vad,
        "segments": [{"start": s, "end": e} for s, e in segments],
        "env": env_applied,
    }
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return

    if not os.path.isfile(args.audio):
        raise SystemExit(f"错误：音频文件不存在：{args.audio}")

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise SystemExit("错误：未安装 faster_whisper（请先 pip install faster-whisper）。")

    # 仅加载一次模型，循环处理全部分段
    model = WhisperModel(
        args.model,
        device="cpu",
        compute_type=args.compute_type,
        cpu_threads=threads,
    )

    words_out = []
    for seg_start, seg_end in segments:
        pcm = decode_pcm_pipe(args.audio, seg_start, seg_end)
        if len(pcm) == 0:
            continue
        segs, _info = model.transcribe(
            pcm,
            word_timestamps=True,
            language=args.language,
            vad_filter=not args.no_vad,
        )
        for s in segs:
            for w in (s.words or []):
                words_out.append({
                    "start": round(seg_start + float(w.start), 3),
                    "end": round(seg_start + float(w.end), 3),
                    "word": w.word,
                })

    if args.out:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(words_out, fh, ensure_ascii=False, indent=2)

    if args.json:
        print(json.dumps(words_out, ensure_ascii=False, indent=2))
    else:
        for item in words_out:
            print(f"{item['start']:7.3f} - {item['end']:7.3f}: {item['word']}")


if __name__ == "__main__":
    main()
