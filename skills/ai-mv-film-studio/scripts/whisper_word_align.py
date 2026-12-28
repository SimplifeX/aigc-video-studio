#!/usr/bin/env python3
"""单次加载、线程可控、零临时文件的 faster_whisper 逐词打轴工具。

核心特性：
  1. 单次加载模型批量跑多段 `--segments`，避免多段打轴反复加载模型占用内存与 CPU；
  2. 通过 `ffmpeg` stdout 管道直接解码 16kHz 单声道 `float32` PCM（零临时 WAV 落盘，绕开 macOS PyAV `metadata_errors`）；
  3. 明确线程配置优先级并如实回报实际生效环境变量（默认不设置不安全的 `KMP_DUPLICATE_LIB_OK=TRUE`，建议从环境层面统一 OpenMP 运行时）；
  4. 可选开启 `--vad-filter` 跳过纯间奏静音段（默认关闭以防弱人声/气声歌词漏词，可按歌曲实测按需开启）。

用法:
  python3 whisper_word_align.py song.flac --segments 0:45,167:172 --language en --json
  python3 whisper_word_align.py song.mp3 --model base --parallel-agents 2 --vad-filter --out words.json
"""
import argparse
import json
import os
import subprocess as sp
import sys

THREAD_ENV_KEYS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)


def compute_cpu_threads(explicit: int = 0, parallel_agents: int = 1, cpus: int = 0) -> int:
    """按主机 CPU 核数与并行 Agent 数计算推荐的 CTranslate2 `cpu_threads`。"""
    if explicit and explicit > 0:
        return int(explicit)
    total = cpus if cpus > 0 else (os.cpu_count() or 4)
    agents = max(1, int(parallel_agents))
    return max(1, min(4, int((total * 0.5) // agents) or 1))


def configure_runtime_env(cpu_threads: int, override_env: bool = False) -> dict:
    """配置线程环境变量并返回实际生效值（不设置 KMP_DUPLICATE_LIB_OK）。

    优先级：
      - override_env=True（如显式传入 --cpu-threads 或 --override-env）：覆盖写入当前进程环境变量；
      - override_env=False（默认自动模式）：尊重调用方已预设的环境变量，未设置时写入推荐值；
      - 返回字典永远反映 `os.environ` 中的真实生效值，避免报告失真。
    """
    t = str(max(1, int(cpu_threads)))
    for k in THREAD_ENV_KEYS:
        if override_env or k not in os.environ:
            os.environ[k] = t
    if override_env or "TOKENIZERS_PARALLELISM" not in os.environ:
        os.environ["TOKENIZERS_PARALLELISM"] = "false"

    effective = {k: os.environ.get(k) for k in THREAD_ENV_KEYS}
    effective["TOKENIZERS_PARALLELISM"] = os.environ.get("TOKENIZERS_PARALLELISM")
    if "KMP_DUPLICATE_LIB_OK" in os.environ:
        effective["KMP_DUPLICATE_LIB_OK"] = os.environ["KMP_DUPLICATE_LIB_OK"]
    return effective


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
    ap = argparse.ArgumentParser(description="单次加载、线程可控、零临时文件的 faster_whisper 批量逐词打轴")
    ap.add_argument("audio", help="音频或视频文件路径")
    ap.add_argument("--segments", default="", help="逗号分隔的起止秒段，如 0:45,167:172（留空跑全曲）")
    ap.add_argument("--model", default="base", help="Whisper 模型名（默认 base）")
    ap.add_argument("--language", default=None, help="语言代码，如 en / zh（留空自动探测）")
    ap.add_argument("--compute-type", default="int8", help="CTranslate2 量化精度（默认 int8）")
    ap.add_argument("--cpu-threads", type=int, default=0, help="显式指定 CTranslate2 cpu_threads 并覆盖线程环境变量")
    ap.add_argument("--override-env", action="store_true", help="用自动计算的线程数强制覆盖已存在的 OMP/BLAS 环境变量")
    ap.add_argument("--parallel-agents", type=int, default=1, help="当前并行 Agent 数量（用于线程预算切分）")
    ap.add_argument("--vad-filter", action="store_true", help="开启 VAD 跳过纯间奏静音段（开启前建议对照歌词防弱人声漏词）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出逐词时间戳")
    ap.add_argument("--out", default="", help="可选输出 JSON 文件路径")
    ap.add_argument("--dry-run", action="store_true", help="仅验证参数、分段与实际生效线程配置，不加载模型")
    args = ap.parse_args()

    threads = compute_cpu_threads(args.cpu_threads, args.parallel_agents)
    override = bool(args.override_env or (args.cpu_threads and args.cpu_threads > 0))
    effective_env = configure_runtime_env(threads, override_env=override)
    segments = parse_segments(args.segments)

    plan = {
        "audio": args.audio,
        "model": args.model,
        "compute_type": args.compute_type,
        "cpu_threads": threads,
        "override_env": override,
        "vad_filter": bool(args.vad_filter),
        "segments": [{"start": s, "end": e} for s, e in segments],
        "effective_env": effective_env,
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
            vad_filter=bool(args.vad_filter),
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
