#!/usr/bin/env python3
"""ai-mv-film-studio/scripts/check_durations.py 单元测试（独立位于 ai-mv-film-studio 技能目录）。"""
import json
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

import check_durations  # noqa: E402


class TestCheckDurations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mv_dur_")
        os.makedirs(os.path.join(self.tmp, "src", "data"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp, "public", "videos"), exist_ok=True)
        for name in ("s01.mp4", "s02.mp4"):
            with open(os.path.join(self.tmp, "public", "videos", name), "wb") as fh:
                fh.write(b"fake")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parallel_dedup_probe_and_overrun_detection(self):
        shots_ts = os.path.join(self.tmp, "src", "data", "shots.ts")
        with open(shots_ts, "w", encoding="utf-8") as fh:
            fh.write(
                "export const SHOTS = [\n"
                '  { id: "S01", video: "videos/s01.mp4", start: 0, end: 4.0, startFromSec: 0.5, playbackRate: 1.0 },\n'
                "  { id: 'S01b', video: 'videos/s01.mp4', start: 4.0, end: 7.0, startFromSec: 1.0, playbackRate: 1.0 },\n"
                '  { id: "S02", video: "videos/s02.mp4", start: 7.0, end: 13.0, startFromSec: 1.0, playbackRate: 1.0 },\n'
                "];\n"
            )
        shots, parse_errs = check_durations.parse_shots(self.tmp, ["src/data/shots.ts"], explicit_files=True)
        self.assertEqual(parse_errs, [])
        self.assertEqual(len(shots), 3)

        calls = []

        def fake_probe(path: str) -> float:
            calls.append(path)
            return 5.0

        issues, unique_n = check_durations.check_shots(shots, workers=2, probe_fn=fake_probe)
        self.assertEqual(unique_n, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(issues), 1)
        self.assertIn("OVERRUN", issues[0])
        self.assertIn("S02", issues[0])

    def test_single_quote_missing_and_zero_shots_rejected(self):
        """回归：单引号缺失文件必须检出，零镜头默认必须退出码 1。"""
        shots_ts = os.path.join(self.tmp, "src", "data", "shots.ts")
        with open(shots_ts, "w", encoding="utf-8") as fh:
            fh.write("export const S = [{id:'S1',video:'videos/missing.mp4',start:0,end:8}];\n")
        res = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "check_durations.py"), "--base", self.tmp, "--files", "src/data/shots.ts"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("MISSING", res.stderr)

        # 空文件零镜头默认报错
        empty_ts = os.path.join(self.tmp, "src", "data", "empty.ts")
        with open(empty_ts, "w", encoding="utf-8") as fh:
            fh.write("export const S = [];\n")
        res_empty = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "check_durations.py"), "--base", self.tmp, "--files", "src/data/empty.ts"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(res_empty.returncode, 0)
        self.assertIn("EMPTY_SHOTS", res_empty.stderr)

    def test_video_stream_shorter_than_audio_stream_caught(self):
        """回归：视频轨 1s、音轨 2s 时，要求画面播放 1.7s 必须判定越界（不被容器总时长误导）。"""
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")

        av_path = os.path.join(self.tmp, "public", "videos", "short_v_long_a.mp4")
        sp.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=red:s=160x120:d=1.0:r=24",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0:sample_rate=44100",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", av_path,
            ],
            check=True,
        )
        manifest = os.path.join(self.tmp, "shots.json")
        with open(manifest, "w", encoding="utf-8") as fh:
            json.dump({"shots": [{"id": "S1", "video": "videos/short_v_long_a.mp4", "start": 0, "end": 1.7}]}, fh)

        res = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "check_durations.py"), "--base", self.tmp, "--manifest", manifest],
            capture_output=True, text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("OVERRUN", res.stderr)

    def test_recommend_flags_hw_uses_bitrate_not_crf(self):
        """回归：硬件加速模式使用 --video-bitrate 且绝不同时传 --crf；软编模式才用 --crf。"""
        hw_final = check_durations.recommend_remotion_flags(
            profile="final", parallel_agents=1, cpus=10, ram_gb=16.0, encoder="hardware"
        )
        self.assertIn("--hardware-acceleration=if-possible", hw_final)
        self.assertIn("--video-bitrate=10M", hw_final)
        self.assertFalse(any(f.startswith("--crf") for f in hw_final), f"硬编不得带 --crf: {hw_final}")
        self.assertIn("--concurrency=4", hw_final)

        hw_draft = check_durations.recommend_remotion_flags(
            profile="draft", parallel_agents=2, cpus=10, ram_gb=16.0, encoder="hardware"
        )
        self.assertIn("--hardware-acceleration=if-possible", hw_draft)
        self.assertIn("--video-bitrate=3M", hw_draft)
        self.assertIn("--scale=0.5", hw_draft)
        self.assertFalse(any(f.startswith("--crf") for f in hw_draft))
        self.assertIn("--concurrency=2", hw_draft)

        sw_final = check_durations.recommend_remotion_flags(
            profile="final", parallel_agents=1, cpus=10, ram_gb=16.0, encoder="software"
        )
        self.assertIn("--hardware-acceleration=disable", sw_final)
        self.assertIn("--crf=18", sw_final)
        self.assertFalse(any(f.startswith("--video-bitrate") for f in sw_final))

    def test_nested_style_object_expression_and_invalid_range_rejected(self):
        """回归：含嵌套 style:{x:1} 的缺片镜头不得漏检；end:1+1 表达式必须报错；非正区间/非正倍速必须拒绝。"""
        # 1. 含嵌套对象 style:{x:1} 的第二镜缺失文件，必须检出 MISSING
        ts_nested = os.path.join(self.tmp, "src", "data", "nested.ts")
        with open(ts_nested, "w", encoding="utf-8") as fh:
            fh.write(
                "const shots = [\n"
                "  {id:'s1',video:'videos/s01.mp4',start:0,end:1},\n"
                "  {id:'s2',video:'videos/missing.mp4',start:0,end:1,style:{x:1}}\n"
                "];\n"
            )
        shots, errs = check_durations.parse_shots(self.tmp, ["src/data/nested.ts"], explicit_files=True)
        self.assertEqual(errs, [])
        self.assertEqual(len(shots), 2)
        issues, _ = check_durations.check_shots(shots, workers=2, probe_fn=lambda _p: 2.0)
        self.assertEqual(len(issues), 1)
        self.assertIn("MISSING", issues[0])
        self.assertIn("s2", issues[0])

        # 2. 表达式 end:1+1 必须报错 UNPARSEABLE_EXPR（绝不误读为 1）
        ts_expr = os.path.join(self.tmp, "src", "data", "expr.ts")
        with open(ts_expr, "w", encoding="utf-8") as fh:
            fh.write("const shots = [{id:'s2',video:'videos/s01.mp4',start:0,end:1+1}];\n")
        _s2, errs2 = check_durations.parse_shots(self.tmp, ["src/data/expr.ts"], explicit_files=True)
        self.assertTrue(any("UNPARSEABLE_EXPR" in e for e in errs2), f"应报表达式错: {errs2}")

        # 3. 非正区间与非正倍速在 manifest 与 TS 下均拒绝
        bad_manifest = os.path.join(self.tmp, "bad_range.json")
        with open(bad_manifest, "w", encoding="utf-8") as fh:
            json.dump({
                "shots": [
                    {"id": "r1", "video": "videos/s01.mp4", "start": 3, "end": 2},
                    {"id": "r2", "video": "videos/s01.mp4", "start": 0, "end": 2, "playbackRate": 0},
                ]
            }, fh)
        _s3, errs3 = check_durations.parse_manifest(self.tmp, bad_manifest)
        self.assertTrue(any("INVALID_RANGE" in e for e in errs3))
        self.assertTrue(any("INVALID_RATE" in e for e in errs3))


if __name__ == "__main__":
    unittest.main()
