#!/usr/bin/env python3
"""collect_blobs.py 增量跳过、硬链接零拷贝与并行同步单元测试。"""
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
import unittest

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(SKILL_ROOT, "scripts")


def run_collect(args: list) -> sp.CompletedProcess:
    return sp.run([sys.executable, os.path.join(SCRIPTS_DIR, "collect_blobs.py")] + args, capture_output=True, text=True)


class TestCollectBlobsPerf(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sd_cbperf_")
        self.blob_dir = os.path.join(self.tmp, "blobs")
        os.makedirs(os.path.join(self.blob_dir, "1", "a"), exist_ok=True)
        self.png_head = b"\x89PNG\r\n\x1a\n"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_state_and_blobs(self, n: int = 6):
        nodes = []
        paths = []
        for i in range(n):
            p = os.path.join(self.blob_dir, "1", "a", f"blob_{i}")
            body = bytes([65 + i]) * (2000 + i * 37)
            with open(p, "wb") as fh:
                fh.write(self.png_head + body)
            sz = os.path.getsize(p)
            paths.append(p)
            nodes.append({
                "id": f"n{i}",
                "type": "image",
                "title": f"S{i:02d}",
                "metadata": {"images": [{"storageKey": f"image:k{i}", "bytes": sz}]},
            })
        state = os.path.join(self.tmp, "state.json")
        with open(state, "w", encoding="utf-8") as fh:
            json.dump({"nodes": nodes, "connections": []}, fh)
        return state, paths

    def test_incremental_skip_and_force_overwrite(self):
        state, _ = self._make_state_and_blobs(4)
        out = os.path.join(self.tmp, "out")
        r1 = run_collect(["--state", state, "--out", out, "--blob-dir", self.blob_dir, "--workers", "4"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("复制 4 / 硬链 0 / 跳过 0", r1.stdout)

        # 二次运行应全部跳过（0 字节重拷贝）
        r2 = run_collect(["--state", state, "--out", out, "--blob-dir", self.blob_dir, "--workers", "4"])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("复制 0 / 硬链 0 / 跳过 4", r2.stdout)

        # --force 强制覆盖
        r3 = run_collect(["--state", state, "--out", out, "--blob-dir", self.blob_dir, "--force"])
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("复制 4 / 硬链 0 / 跳过 0", r3.stdout)

    def test_hardlink_zero_copy_shares_inode(self):
        state, src_paths = self._make_state_and_blobs(3)
        out = os.path.join(self.tmp, "out_hl")
        r1 = run_collect(["--state", state, "--out", out, "--blob-dir", self.blob_dir, "--link-mode", "hardlink"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("硬链 3", r1.stdout)

        with open(os.path.join(out, "manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        for src, entry in zip(src_paths, manifest):
            self.assertEqual(os.stat(src).st_ino, os.stat(entry["file"]).st_ino)


if __name__ == "__main__":
    unittest.main()
