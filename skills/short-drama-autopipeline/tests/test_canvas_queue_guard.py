#!/usr/bin/env python3
"""canvas_queue_guard.py 单元测试。"""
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

import canvas_queue_guard  # noqa: E402


class TestCanvasQueueGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sd_qguard_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_duration_weighted_slots_and_risk_detection(self):
        state = {
            "nodes": [
                {
                    "id": "v1", "type": "video", "title": "S01_12s",
                    "status": "running",
                    "metadata": {"model": "ch::minimax-h3", "seconds": 12, "vquality": "720"},
                },
                {
                    "id": "v2", "type": "video", "title": "S02_ref2va",
                    "status": "loading",
                    "metadata": {"model": "ch::minimax-h3", "seconds": 6, "videoMode": "reference", "videoPreset": "action"},
                },
                {
                    "id": "cfg_bad_qwen", "type": "config", "title": "S04_qwen",
                    "status": "idle",
                    "metadata": {
                        "model": "ch::qwen-image-2.1",
                        "quality": "high",
                        "references": ["image:1", "image:2", "image:3", "image:4"],
                    },
                },
                {
                    "id": "cfg_bad_vid", "type": "config", "title": "S05_vid",
                    "status": "idle",
                    "metadata": {"model": "ch::minimax-h3", "seconds": 15, "vquality": "1080"},
                },
                {
                    "id": "done_v", "type": "video", "title": "S00_done",
                    "status": "success",
                    "metadata": {"bytes": 4200000},
                },
            ]
        }
        proj_state = {
            "shots": [{"id": "s00", "video_node": "already_known", "video_bytes": 1234}]
        }
        res = canvas_queue_guard.analyze_canvas(state, project_state=proj_state)
        # v1 (12s -> 1.5) + v2 (reference -> 2.0) = 3.5 > 3.0 -> 0 safe slots
        self.assertEqual(res["video_queue"]["active_count"], 2)
        self.assertEqual(res["video_queue"]["weighted_slots_used"], 3.5)
        self.assertEqual(res["video_queue"]["safe_to_submit_short"], 0)
        self.assertEqual(res["video_queue"]["safe_to_submit_long"], 0)
        self.assertEqual(len(res["idle_configs"]), 2)
        self.assertEqual(len(res["newly_completed"]), 1)
        self.assertEqual(res["newly_completed"][0]["id"], "done_v")
        self.assertEqual(res["recommended_poll_sec"], 240)
        # 4 risk warnings: ref2va+action, qwen 4-ref high, seconds=15, vquality=1080
        self.assertEqual(len(res["risk_warnings"]), 4)

    def test_cli_json_and_strict_exit(self):
        state_path = os.path.join(self.tmp, "state.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({
                "nodes": [
                    {"id": "c1", "type": "config", "title": "ok", "metadata": {"model": "ch::minimax-h3", "seconds": 5, "vquality": "720"}},
                ]
            }, fh)
        cmd = [sys.executable, os.path.join(SCRIPTS_DIR, "canvas_queue_guard.py"), "--state", state_path, "--json", "--strict"]
        proc = sp.run(cmd, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["video_queue"]["safe_to_submit_short"], 3)
        self.assertEqual(out["video_queue"]["safe_to_submit_long"], 2)
        self.assertEqual(out["recommended_poll_sec"], 0)


if __name__ == "__main__":
    unittest.main()
