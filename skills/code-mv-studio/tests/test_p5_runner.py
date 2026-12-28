#!/usr/bin/env python3
"""code-mv-studio/scripts/render_p5_parallel.mjs 语法、分片护栏与端到端回归测试。"""
import json
import os
import shutil
import subprocess as sp
import tempfile
import unittest

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(SKILL_ROOT, "scripts", "render_p5_parallel.mjs")


class TestP5ParallelRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="code_mv_p5_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_chunks_decoupled_from_workers_and_range_guards(self):
        if not shutil.which("node"):
            self.skipTest("node unavailable")

        chk = sp.run(["node", "--check", RUNNER], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        # 变更 workers（4 -> 2）绝不得改变默认 4 分片的帧区间
        r4 = sp.run(
            ["node", RUNNER, "--frames", "120", "--fps", "30", "--workers", "4", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        d4 = json.loads(r4.stdout)

        r2 = sp.run(
            ["node", RUNNER, "--frames", "120", "--fps", "30", "--workers", "2", "--only-chunks", "1", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        d2 = json.loads(r2.stdout)

        self.assertEqual(
            [(c["startFrame"], c["endFrame"]) for c in d4["chunks"]],
            [(c["startFrame"], c["endFrame"]) for c in d2["chunks"]],
        )
        self.assertEqual([c["render"] for c in d2["chunks"]], [False, True, False, False])
        # 默认必须保留浏览器沙箱与 audioSync=pad
        self.assertTrue(d4["sandboxEnabled"])
        self.assertNotIn("--no-sandbox", d4["browserArgs"])
        self.assertEqual(d4["audioSync"], "pad")

        # 越界 --only-chunks 必须报错退出
        bad_range = sp.run(
            ["node", RUNNER, "--frames", "120", "--fps", "30", "--chunks", "2", "--only-chunks", "2", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(bad_range.returncode, 0)
        self.assertIn("越界", bad_range.stderr)

        # 显式缺失 --audio 必须报错，不得静默导出无声视频
        bad_audio = sp.run(
            ["node", RUNNER, "--root", self.tmp, "--frames", "120", "--fps", "30", "--audio", "assets/missing.m4a", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(bad_audio.returncode, 0)
        self.assertIn("音频文件", bad_audio.stderr)

    def test_relative_audio_resolves_against_root_and_mismatched_sidecar_rejected(self):
        if not shutil.which("node"):
            self.skipTest("node unavailable")
        assets_dir = os.path.join(self.tmp, "assets")
        os.makedirs(assets_dir, exist_ok=True)
        audio_file = os.path.join(assets_dir, "song.wav")
        with open(audio_file, "wb") as fh:
            fh.write(b"RIFF")

        # 即使工作目录不在 --root，也能相对 --root 找到 assets/song.wav
        ok = sp.run(
            ["node", RUNNER, "--root", self.tmp, "--frames", "120", "--fps", "30", "--audio", "assets/song.wav", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        data = json.loads(ok.stdout)
        self.assertEqual(os.path.realpath(data["audio"]), os.path.realpath(audio_file))

        # 构造伪造的旧 4 分片 sidecar（chunk_00 覆盖 0..30），尝试用 --chunks 2 --only-chunks 1 复用应被拒绝
        cdir = os.path.join(self.tmp, "out_chunks")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "chunk_00.mp4"), "wb") as fh:
            fh.write(b"fake")
        with open(os.path.join(cdir, "chunk_00.meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": 0, "startFrame": 0, "endFrame": 30, "fps": 30, "width": 320, "height": 180, "encoder": "libx264", "gop": 30, "timescale": 30000}, fh)

        mismatch = sp.run(
            [
                "node", RUNNER, "--root", self.tmp,
                "--frames", "120", "--fps", "30", "--width", "320", "--height", "180",
                "--chunks", "2", "--only-chunks", "1", "--encoder", "libx264",
            ],
            capture_output=True, text=True,
        )
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("参数不匹配", mismatch.stderr)

    def test_error_mode_probes_audio_stream_not_container_duration(self):
        """回归：4s 视频轨 + 2s 音频轨混合容器在 --audio-sync error 下必须拒绝（不误信 4s 容器总时长）。"""
        if not shutil.which("node") or not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("node/ffmpeg/ffprobe unavailable")

        mixed = os.path.join(self.tmp, "mixed_v4_a2.mp4")
        sp.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=red:s=160x90:r=24:d=4",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=2",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", mixed,
            ],
            check=True,
        )
        r_err = sp.run(
            [
                "node", RUNNER, "--root", self.tmp, "--frames", "120", "--fps", "30",
                "--audio", mixed, "--audio-sync", "error", "--encoder", "libx264", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertNotEqual(r_err.returncode, 0)
        self.assertIn("音频时长", r_err.stderr)

        r_pad = sp.run(
            [
                "node", RUNNER, "--root", self.tmp, "--frames", "120", "--fps", "30",
                "--audio", mixed, "--audio-sync", "pad", "--encoder", "libx264", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r_pad.returncode, 0, r_pad.stderr)


if __name__ == "__main__":
    unittest.main()
