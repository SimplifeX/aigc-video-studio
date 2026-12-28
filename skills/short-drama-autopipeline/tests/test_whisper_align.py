#!/usr/bin/env python3
"""ai-mv-film-studio/scripts/whisper_word_align.py 单元测试（不下载模型）。"""
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
import unittest
import wave

import numpy as np

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
MV_SCRIPTS = os.path.join(REPO_ROOT, "skills", "ai-mv-film-studio", "scripts")
if MV_SCRIPTS not in sys.path:
    sys.path.insert(0, MV_SCRIPTS)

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

    def test_dry_run_cli_and_pcm_pipe(self):
        wav_path = os.path.join(self.tmp, "sample.wav")
        sr = 16000
        t = np.arange(sr) / sr
        pcm = (np.sin(2 * np.pi * 440 * t) * 16000).astype(np.int16)
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())

        res = sp.run(
            [
                sys.executable,
                os.path.join(MV_SCRIPTS, "whisper_word_align.py"),
                wav_path,
                "--segments", "0:0.5,0.5:1.0",
                "--parallel-agents", "2",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        plan = json.loads(res.stdout)
        self.assertTrue(plan["vad_filter"])
        self.assertEqual(len(plan["segments"]), 2)
        self.assertEqual(plan["env"]["TOKENIZERS_PARALLELISM"], "false")

        if shutil.which("ffmpeg"):
            arr = whisper_word_align.decode_pcm_pipe(wav_path, 0.2, 0.7)
            self.assertEqual(arr.dtype, np.float32)
            self.assertGreater(len(arr), 7000)


if __name__ == "__main__":
    unittest.main()
