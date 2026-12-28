#!/usr/bin/env python3
"""ai-mv-film-studio/scripts/whisper_word_align.py 单元测试（独立位于 ai-mv-film-studio 技能目录）。"""
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
import unittest
import wave

import numpy as np

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(SKILL_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import whisper_word_align  # noqa: E402


class TestWhisperWordAlign(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mv_walign_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_segments_and_thread_cap(self):
        segs = whisper_word_align.parse_segments("0:45, 167.0:171.2")
        self.assertEqual(segs, [(0.0, 45.0), (167.0, 171.2)])
        self.assertEqual(whisper_word_align.parse_segments(""), [(0.0, None)])
        with self.assertRaises(ValueError):
            whisper_word_align.parse_segments("10:5")

        self.assertEqual(whisper_word_align.compute_cpu_threads(0, parallel_agents=1, cpus=10), 4)
        self.assertEqual(whisper_word_align.compute_cpu_threads(0, parallel_agents=2, cpus=10), 2)
        self.assertEqual(whisper_word_align.compute_cpu_threads(3, parallel_agents=4, cpus=10), 3)

    def test_no_default_kmp_bypass_and_truthful_effective_env(self):
        """回归：默认不设置 KMP_DUPLICATE_LIB_OK；预设 OMP_NUM_THREADS=16 时如实回报 16，显式覆盖时才改写。"""
        base_env = {k: v for k, v in os.environ.items() if k not in ("KMP_DUPLICATE_LIB_OK", "OMP_NUM_THREADS")}
        base_env["OMP_NUM_THREADS"] = "16"

        # 1. 自动模式尊重外部 OMP_NUM_THREADS=16 且如实回报
        r1 = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "whisper_word_align.py"), "dummy.wav", "--parallel-agents", "2", "--dry-run"],
            capture_output=True, text=True, env=base_env,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        p1 = json.loads(r1.stdout)
        self.assertNotIn("KMP_DUPLICATE_LIB_OK", p1["effective_env"])
        self.assertEqual(p1["effective_env"]["OMP_NUM_THREADS"], "16")
        self.assertFalse(p1["vad_filter"])

        # 2. 显式 --cpu-threads 2 覆盖并回报实际生效值 "2"
        r2 = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "whisper_word_align.py"), "dummy.wav", "--cpu-threads", "2", "--dry-run"],
            capture_output=True, text=True, env=base_env,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        p2 = json.loads(r2.stdout)
        self.assertNotIn("KMP_DUPLICATE_LIB_OK", p2["effective_env"])
        self.assertEqual(p2["effective_env"]["OMP_NUM_THREADS"], "2")
        self.assertTrue(p2["override_env"])

    def test_pcm_pipe_decoding(self):
        wav_path = os.path.join(self.tmp, "sample.wav")
        sr = 16000
        t = np.arange(sr) / sr
        pcm = (np.sin(2 * np.pi * 440 * t) * 16000).astype(np.int16)
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())

        if shutil.which("ffmpeg"):
            arr = whisper_word_align.decode_pcm_pipe(wav_path, 0.2, 0.7)
            self.assertEqual(arr.dtype, np.float32)
            self.assertGreater(len(arr), 7000)


if __name__ == "__main__":
    unittest.main()
