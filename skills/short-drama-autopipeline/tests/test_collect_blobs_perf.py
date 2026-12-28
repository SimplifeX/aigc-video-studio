#!/usr/bin/env python3
"""collect_blobs.py 增量跳过、原子替换、写时复制与安全防回归单元测试。"""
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

import collect_blobs  # noqa: E402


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
        self.assertIn("复制 4 / 写时复制 0 / 跳过 0", r1.stdout)

        # 二次运行应全部跳过（全量校验一致）
        r2 = run_collect(["--state", state, "--out", out, "--blob-dir", self.blob_dir, "--workers", "4"])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("复制 0 / 写时复制 0 / 跳过 4", r2.stdout)

        # --force 强制覆盖
        r3 = run_collect(["--state", state, "--out", out, "--blob-dir", self.blob_dir, "--force"])
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("复制 4 / 写时复制 0 / 跳过 0", r3.stdout)

    def test_legacy_hardlink_overwrite_never_mutates_source(self):
        """回归：目标 D 已是原件 A 的旧硬链接时，同步 B -> D 必须原子替换且绝不改写 A。"""
        src_a = os.path.join(self.tmp, "A.bin")
        src_b = os.path.join(self.tmp, "B.bin")
        dst = os.path.join(self.tmp, "D.bin")
        data_a = b"A" * 200
        data_b = b"B" * 200
        with open(src_a, "wb") as fh:
            fh.write(data_a)
        with open(src_b, "wb") as fh:
            fh.write(data_b)
        os.link(src_a, dst)

        mode = collect_blobs.transfer_blob(src_b, dst, 200, link_mode="copy")
        self.assertEqual(mode, "copied")
        with open(src_a, "rb") as fh:
            self.assertEqual(fh.read(), data_a, "原件 A 不得被改写")
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), data_b)

    def test_same_size_same_head_tail_middle_diff_not_skipped(self):
        """回归：同大小且首尾 64 字节相同、仅中段 72 字节不同时，不得误跳过。"""
        head = b"H" * 64
        tail = b"T" * 64
        old_data = head + (b"1" * 72) + tail
        new_data = head + (b"2" * 72) + tail
        src = os.path.join(self.tmp, "src_mid.bin")
        dst = os.path.join(self.tmp, "dst_mid.bin")
        with open(dst, "wb") as fh:
            fh.write(old_data)
        with open(src, "wb") as fh:
            fh.write(new_data)

        mode = collect_blobs.transfer_blob(src, dst, len(new_data), link_mode="copy")
        self.assertEqual(mode, "copied")
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), new_data)

    def test_interrupted_copy_preserves_existing_dst_and_cleans_tmp(self):
        """回归：复制中途异常中断时，旧目标完整保留且不残留临时文件。"""
        src = os.path.join(self.tmp, "src_new.bin")
        dst_dir = os.path.join(self.tmp, "atomic_out")
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, "D.bin")
        with open(src, "wb") as fh:
            fh.write(b"N" * 300)
        with open(dst, "wb") as fh:
            fh.write(b"O" * 300)

        def broken_copy(_src: str, tmp_dst: str):
            with open(tmp_dst, "wb") as fh:
                fh.write(b"PARTIAL")
            raise OSError("simulated disk interruption")

        with self.assertRaises(OSError):
            collect_blobs.transfer_blob(src, dst, 300, link_mode="copy", copy_fn=broken_copy)

        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), b"O" * 300, "中断后旧目标应保持不变")
        self.assertEqual(os.listdir(dst_dir), ["D.bin"], "不得残留临时文件")

    def test_cow_clone_mode_is_isolated_from_source(self):
        """回归：clone 模式修改目标文件时，绝不影响原件。"""
        src = os.path.join(self.tmp, "src_cow.bin")
        dst = os.path.join(self.tmp, "dst_cow.bin")
        orig = b"C" * 4096
        with open(src, "wb") as fh:
            fh.write(orig)

        mode = collect_blobs.transfer_blob(src, dst, len(orig), link_mode="clone")
        self.assertIn(mode, ("cloned", "copied"))
        with open(dst, "r+b") as fh:
            fh.write(b"MUTATED")
        with open(src, "rb") as fh:
            self.assertEqual(fh.read(), orig, "修改目标不得影响原件")

    def test_suffix_and_case_collisions_produce_unique_files(self):
        """回归：S1 / S1 / S1_1 及大小写碰撞 ShotA / shota 在单线程和并行模式下均生成唯一文件且内容一致。"""
        specs = [
            ("n1", "S1", b"1", 200),
            ("n2", "S1", b"2", 201),
            ("n3", "S1_1", b"3", 202),
            ("n4", "ShotA", b"4", 203),
            ("n5", "shota", b"5", 204),
        ]
        nodes = []
        expected_bytes = {}
        mp4_hdr = b"\x00\x00\x00\x18ftypmp42"
        for idx, (nid, title, ch, total_sz) in enumerate(specs):
            content = mp4_hdr + ch * (total_sz - len(mp4_hdr))
            p = os.path.join(self.blob_dir, "1", "a", f"coll_{idx}")
            with open(p, "wb") as fh:
                fh.write(content)
            expected_bytes[nid] = content
            nodes.append({
                "id": nid,
                "type": "video",
                "title": title,
                "metadata": {"storageKey": f"video:k{idx}", "bytes": total_sz},
            })
        state = os.path.join(self.tmp, "coll_state.json")
        with open(state, "w", encoding="utf-8") as fh:
            json.dump({"nodes": nodes, "connections": []}, fh)

        for workers in ("1", "4", "20"):
            out = os.path.join(self.tmp, f"out_w{workers}")
            res = run_collect(["--state", state, "--out", out, "--blob-dir", self.blob_dir, "--workers", workers])
            self.assertEqual(res.returncode, 0, res.stderr)
            if workers == "20":
                self.assertIn("已自动封顶为 8", res.stderr)
            with open(os.path.join(out, "manifest.json"), encoding="utf-8") as fh:
                manifest = json.load(fh)
            self.assertEqual(len(manifest), 5)
            paths_lower = [os.path.basename(m["file"]).lower() for m in manifest]
            self.assertEqual(len(set(paths_lower)), 5, f"发现大小写或后缀路径冲突：{paths_lower}")
            for m in manifest:
                with open(m["file"], "rb") as fh:
                    got = fh.read()
                self.assertEqual(len(got), m["bytes"])
                self.assertEqual(got, expected_bytes[m["node"]])


if __name__ == "__main__":
    unittest.main()
