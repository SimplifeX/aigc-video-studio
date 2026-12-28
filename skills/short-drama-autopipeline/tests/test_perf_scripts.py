#!/usr/bin/env python3
"""f0_check.py 向量化 FFT/批量并行 与 contact_sheet.py 并发缩放单元测试。"""
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
import unittest
import wave

import numpy as np
from PIL import Image

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(SKILL_ROOT, "scripts")


def _write_tone(path: str, freq: float, dur: float = 1.0, sr: int = 16000):
    t = np.arange(int(sr * dur)) / sr
    sig = 0.5 * np.sin(2 * np.pi * freq * t) + 0.25 * np.sin(2 * np.pi * 2 * freq * t)
    pcm = np.clip(sig * 32767, -32768, 32767).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


class TestPerfScripts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sd_perf_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_f0_batch_parallel_json(self):
        w1 = os.path.join(self.tmp, "a.wav")
        w2 = os.path.join(self.tmp, "b.wav")
        _write_tone(w1, 140.0)
        _write_tone(w2, 320.0)
        res = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "f0_check.py"), w1, w2, "--workers", "2", "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(len(data), 2)
        self.assertLessEqual(abs(data[0]["hz"] - 140.0), 5.0)
        self.assertLessEqual(abs(data[1]["hz"] - 320.0), 5.0)

        res_cap = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "f0_check.py"), w1, w2, "--workers", "32", "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_cap.returncode, 0, res_cap.stderr)
        self.assertIn("已自动封顶为 8", res_cap.stderr)

    def test_contact_sheet_parallel_jpeg_draft(self):
        imgs = []
        for i in range(8):
            p = os.path.join(self.tmp, f"frame_{i:02d}.jpg")
            Image.new("RGB", (1280, 720), (i * 30 % 255, 80, 140)).save(p, quality=90)
            imgs.append(p)
        out = os.path.join(self.tmp, "grid.jpg")
        res = sp.run(
            [
                sys.executable,
                os.path.join(SCRIPTS_DIR, "contact_sheet.py"),
                "--files", ",".join(imgs),
                "--cols", "4",
                "--cell-w", "240",
                "--workers", "4",
                "--out", out,
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        with Image.open(out) as im:
            self.assertEqual(im.size[0], 960)
            self.assertGreater(im.size[1], 0)

        # 显式传入超出上限的 --workers 必须封顶并提示
        out_cap = os.path.join(self.tmp, "grid_cap.jpg")
        res_cap = sp.run(
            [
                sys.executable,
                os.path.join(SCRIPTS_DIR, "contact_sheet.py"),
                "--files", ",".join(imgs),
                "--cols", "4",
                "--cell-w", "240",
                "--workers", "32",
                "--out", out_cap,
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_cap.returncode, 0, res_cap.stderr)
        self.assertIn("已自动封顶为 8", res_cap.stderr)


if __name__ == "__main__":
    unittest.main()
