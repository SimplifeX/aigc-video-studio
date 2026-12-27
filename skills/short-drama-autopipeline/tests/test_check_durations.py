#!/usr/bin/env python3
"""ai-mv-film-studio/scripts/check_durations.py 单元测试。"""
import os
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
MV_SCRIPTS = os.path.join(REPO_ROOT, "skills", "ai-mv-film-studio", "scripts")
if MV_SCRIPTS not in sys.path:
    sys.path.insert(0, MV_SCRIPTS)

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
                'export const SHOTS = [\n'
                '  { id: "S01", video: "videos/s01.mp4", start: 0, end: 4.0, startFromSec: 0.5, playbackRate: 1.0 },\n'
                '  { id: "S01b", video: "videos/s01.mp4", start: 4.0, end: 7.0, startFromSec: 1.0, playbackRate: 1.0 },\n'
                '  { id: "S02", video: "videos/s02.mp4", start: 7.0, end: 13.0, startFromSec: 1.0, playbackRate: 1.0 },\n'
                '];\n'
            )
        shots = check_durations.parse_shots(self.tmp, ["src/data/shots.ts"])
        self.assertEqual(len(shots), 3)

        calls = []

        def fake_probe(path: str) -> float:
            calls.append(path)
            return 5.0

        issues, unique_n = check_durations.check_shots(shots, workers=2, probe_fn=fake_probe)
        # s01.mp4 被复用 2 次，但去重后只应调用 1 次 probe
        self.assertEqual(unique_n, 2)
        self.assertEqual(len(calls), 2)
        # S02 need = 1.0 + 6.0 = 7.0 > 5.0 -> 1 overrun
        self.assertEqual(len(issues), 1)
        self.assertIn("OVERRUN", issues[0])
        self.assertIn("S02", issues[0])

    def test_recommend_flags_scales_with_ram_and_parallel_agents(self):
        solo_final = check_durations.recommend_remotion_flags(profile="final", parallel_agents=1, cpus=10, ram_gb=16.0)
        self.assertIn("--hardware-acceleration=if-possible", solo_final)
        self.assertIn("--concurrency=4", solo_final)
        self.assertIn("--image-format=jpeg", solo_final)
        self.assertIn("--crf=18", solo_final)

        multi_draft = check_durations.recommend_remotion_flags(profile="draft", parallel_agents=2, cpus=10, ram_gb=16.0)
        self.assertIn("--concurrency=2", multi_draft)
        self.assertIn("--scale=0.67", multi_draft)
        self.assertIn("--crf=22", multi_draft)

        alpha_final = check_durations.recommend_remotion_flags(profile="final", parallel_agents=1, cpus=10, ram_gb=16.0, has_alpha=True)
        self.assertNotIn("--image-format=jpeg", alpha_final)


if __name__ == "__main__":
    unittest.main()
