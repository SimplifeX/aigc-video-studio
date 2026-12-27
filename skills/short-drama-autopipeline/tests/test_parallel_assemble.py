#!/usr/bin/env python3
"""parallel_assemble.py 与 preflight.py 硬件编码探测单元测试。"""
import os
import shutil
import subprocess as sp
import sys
import tempfile
import unittest

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(SKILL_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import parallel_assemble  # noqa: E402
import preflight  # noqa: E402


class TestParallelAssemble(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sd_pasm_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_select_encoder_priority(self):
        self.assertEqual(
            parallel_assemble.select_video_encoder("auto", {"libx264", "h264_nvenc"}),
            "h264_nvenc",
        )
        self.assertEqual(
            parallel_assemble.select_video_encoder("libx264", {"libx264", "h264_videotoolbox"}),
            "libx264",
        )
        self.assertEqual(
            parallel_assemble.select_video_encoder("auto", {"libx264"}),
            "libx264",
        )

    def test_preflight_ffmpeg_reports_encoder_and_workers(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")
        status, detail = preflight.check_ffmpeg()
        self.assertEqual(status, "OK")
        self.assertIn("workers=", detail)

    def test_parallel_norm_cache_and_stream_copy_concat(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")

        s1 = os.path.join(self.tmp, "s1.mp4")
        s2 = os.path.join(self.tmp, "s2.mp4")
        for idx, (path, size) in enumerate(((s1, "320x240"), (s2, "400x300"))):
            sp.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c=blue:s={size}:d=0.6:r=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6:sample_rate=44100",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", path,
                ],
                check=True,
            )

        manifest = {
            "width": 320,
            "height": 240,
            "fps": 24,
            "audio_rate": 44100,
            "shots": [
                {"id": "S01", "input": s1, "start": 0.0, "end": 0.5, "gain_db": 0.0},
                {"id": "S02", "input": s2, "start": 0.0, "end": 0.5, "gain_db": 1.0},
            ],
        }
        norm_dir = os.path.join(self.tmp, "norm")
        out1 = os.path.join(self.tmp, "out1.mp4")
        res1 = parallel_assemble.assemble_manifest(
            manifest, out1, norm_dir, encoder_pref="auto", workers=2
        )
        self.assertEqual(res1["total_shots"], 2)
        self.assertEqual(res1["cache_hits"], 0)
        self.assertTrue(res1["stream_copy"])
        self.assertTrue(os.path.isfile(out1))

        # 第二次运行应 100% 命中增量缓存
        out2 = os.path.join(self.tmp, "out2.mp4")
        res2 = parallel_assemble.assemble_manifest(
            manifest, out2, norm_dir, encoder_pref="auto", workers=2
        )
        self.assertEqual(res2["cache_hits"], 2)
        self.assertTrue(os.path.isfile(out2))


if __name__ == "__main__":
    unittest.main()
