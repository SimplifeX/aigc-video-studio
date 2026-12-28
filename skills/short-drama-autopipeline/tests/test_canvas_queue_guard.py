#!/usr/bin/env python3
"""canvas_queue_guard.py 单元测试（含任务 ID 去重、未知活跃任务阻断、生图超并发 strict 与脱敏真实状态样本）。"""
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
        # 同 ID v1 同时出现在 status.tasks 中，必须按任务 ID 去重不重复扣槽
        status_data = {
            "summary": {"running": 2, "queued": 0},
            "tasks": [
                {"id": "v1", "status": "running", "model": "ch::minimax-h3"},
                {"id": "v2", "status": "loading", "model": "ch::minimax-h3"},
            ],
        }
        proj_state = {
            "shots": [{"id": "s00", "video_node": "already_known", "video_bytes": 1234}]
        }
        res = canvas_queue_guard.analyze_canvas(state, status_data=status_data, project_state=proj_state)
        self.assertTrue(res["weights_are_configurable_estimates"])
        self.assertFalse(res["needs_verification"])
        self.assertEqual(res["video_queue"]["active_count"], 2)
        self.assertEqual(res["video_queue"]["weighted_slots_used"], 3.5)
        self.assertEqual(res["video_queue"]["safe_to_submit"], {"short": 0, "medium": 0, "long": 0, "ref2va": 0})
        self.assertEqual(len(res["idle_configs"]), 2)
        self.assertEqual(len(res["newly_completed"]), 1)
        self.assertEqual(res["recommended_poll_sec"], 240)
        self.assertEqual(len(res["risk_warnings"]), 4)

    def test_unknown_active_tasks_block_submission_and_require_poll(self):
        """回归：画布 nodes 为空但 status 报 running=2 时，必须标记未知等待核实，禁止放行新任务与 0s 轮询。"""
        res = canvas_queue_guard.analyze_canvas(
            {"nodes": []},
            status_data={"summary": {"running": 2, "queued": 0}, "tasks": []},
        )
        self.assertTrue(res["needs_verification"])
        self.assertEqual(res["unknown_active"]["count"], 2)
        self.assertEqual(res["video_queue"]["safe_to_submit"], {"short": 0, "medium": 0, "long": 0, "ref2va": 0})
        self.assertEqual(res["image_queue"]["safe_to_submit"], 0)
        self.assertGreater(res["recommended_poll_sec"], 0)

    def test_strict_fails_on_image_concurrency_overflow(self):
        """回归：5 个运行中的图片节点超过默认上限 4 时，--strict 必须返回退出码 1。"""
        state_path = os.path.join(self.tmp, "img_overflow.json")
        nodes = [
            {"id": f"img_{i}", "type": "image", "title": f"I{i}", "status": "running", "metadata": {"model": "ch::qwen-image-2.1"}}
            for i in range(5)
        ]
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"nodes": nodes}, fh)
        proc = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "canvas_queue_guard.py"), "--state", state_path, "--json", "--strict"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 1)
        out = json.loads(proc.stdout)
        self.assertTrue(out["image_queue"]["over_limit"])
        self.assertEqual(out["image_queue"]["safe_to_submit"], 0)

    def test_four_tier_video_capacity_on_sanitized_state(self):
        """脱敏真实画布结构：1 条 8s 中镜在跑（1.25 槽）时，4 档剩余可投递数分别精确计算。"""
        state_path = os.path.join(self.tmp, "sanitized.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({
                "nodes": [
                    {"id": "v_med", "type": "video", "title": "S03_8s", "status": "running", "metadata": {"model": "ch::minimax-h3", "seconds": 8, "vquality": "720"}},
                    {"id": "c_idle", "type": "config", "title": "S04_cfg", "status": "idle", "metadata": {"model": "ch::minimax-h3", "seconds": 5, "vquality": "720"}},
                ]
            }, fh)
        proc = sp.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "canvas_queue_guard.py"), "--state", state_path, "--json", "--strict"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        # 剩余 3.0 - 1.25 = 1.75 槽 -> short(1.0)=1, medium(1.25)=1, long(1.5)=1, ref2va(2.0)=0
        self.assertEqual(out["video_queue"]["safe_to_submit"], {"short": 1, "medium": 1, "long": 1, "ref2va": 0})
        self.assertEqual(out["recommended_poll_sec"], 150)

    def test_align_task_node_id_and_merge_metadata_before_billing(self):
        """回归：任务 id=job1 且 nodeId=v1 必须去重计 1 条 1.5 槽；同 ID 补全 videoMode=reference 计 2.0 槽；冲突则等待核实。"""
        # 1. job1 -> nodeId=v1 不得重复计费
        res1 = canvas_queue_guard.analyze_canvas(
            {"nodes": [{"id": "v1", "type": "video", "status": "running", "metadata": {"model": "ch::minimax-h3", "seconds": 12}}]},
            status_data={"summary": {"running": 1}, "tasks": [{"id": "job1", "nodeId": "v1", "status": "running"}]},
        )
        self.assertFalse(res1["needs_verification"])
        self.assertEqual(res1["video_queue"]["active_count"], 1)
        self.assertEqual(res1["video_queue"]["weighted_slots_used"], 1.5)

        # 2. 节点缺 videoMode，实时任务带 videoMode=reference -> 合并后按 2.0 槽计，仅剩 1 条短镜
        res2 = canvas_queue_guard.analyze_canvas(
            {"nodes": [{"id": "v1", "type": "video", "status": "running", "metadata": {"model": "ch::minimax-h3"}}]},
            status_data={"summary": {"running": 1}, "tasks": [{"id": "v1", "status": "running", "videoMode": "reference"}]},
        )
        self.assertFalse(res2["needs_verification"])
        self.assertEqual(res2["video_queue"]["active_count"], 1)
        self.assertEqual(res2["video_queue"]["weighted_slots_used"], 2.0)
        self.assertEqual(res2["video_queue"]["safe_to_submit_short"], 1)

        # 3. 节点与任务模式冲突 -> 转入 needs_verification 暂停放行
        res3 = canvas_queue_guard.analyze_canvas(
            {"nodes": [{"id": "v1", "type": "video", "status": "running", "metadata": {"model": "ch::minimax-h3", "videoMode": "frames"}}]},
            status_data={"summary": {"running": 1}, "tasks": [{"id": "v1", "status": "running", "videoMode": "reference"}]},
        )
        self.assertTrue(res3["needs_verification"])
        self.assertTrue(len(res3["merge_conflicts"]) >= 1)
        self.assertEqual(res3["video_queue"]["safe_to_submit_short"], 0)


if __name__ == "__main__":
    unittest.main()
