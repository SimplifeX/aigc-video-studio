#!/usr/bin/env python3
"""code-mv-studio/scripts/render_p5_parallel.mjs 语法与调度规划单元测试。"""
import json
import os
import shutil
import subprocess as sp
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
RUNNER = os.path.join(REPO_ROOT, "skills", "code-mv-studio", "scripts", "render_p5_parallel.mjs")


class TestP5ParallelRunner(unittest.TestCase):
    def test_node_syntax_and_dry_run_chunk_plan(self):
        if not shutil.which("node"):
            self.skipTest("node unavailable")

        # 语法检查
        chk = sp.run(["node", "--check", RUNNER], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        # 全量 dry-run + 局部 chunk 重渲筛选 + 多 Agent 降并发验证
        res = sp.run(
            [
                "node", RUNNER,
                "--frames", "1200", "--fps", "30",
                "--chunks", "4", "--only-chunks", "1,3",
                "--scale", "0.5", "--parallel-agents", "2",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["viewport"], "960x540")
        self.assertEqual(len(data["chunks"]), 4)
        self.assertEqual([c["render"] for c in data["chunks"]], [False, True, False, True])
        self.assertEqual(data["chunks"][0]["startFrame"], 0)
        self.assertEqual(data["chunks"][-1]["endFrame"], 1200)
        self.assertGreaterEqual(data["workers"], 1)
        self.assertLessEqual(data["workers"], 4)


if __name__ == "__main__":
    unittest.main()
