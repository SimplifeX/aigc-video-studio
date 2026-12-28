#!/usr/bin/env python3
"""parallel_assemble.py 与 preflight.py 硬件编码探测、缓存安全与混合音轨单元测试。"""
import io
import os
import shutil
import struct
import subprocess as sp
import sys
import tempfile
import unittest

from PIL import Image

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(SKILL_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import parallel_assemble  # noqa: E402
import preflight  # noqa: E402


def _make_clip(path: str, color: str, size: str = "160x120", dur: float = 0.6, with_audio: bool = True):
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s={size}:d={dur}:r=24",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}:sample_rate=44100"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    else:
        cmd += ["-an"]
    cmd.append(path)
    sp.run(cmd, check=True)


def _pad_mp4_free_box(path: str, target_size: int):
    cur = os.path.getsize(path)
    pad = target_size - cur
    assert pad >= 8, f"target_size too small ({target_size} <= {cur})"
    with open(path, "ab") as fh:
        fh.write(struct.pack(">I4s", pad, b"free") + b"\x00" * (pad - 8))


def _first_frame_rgb(path: str) -> tuple:
    raw = sp.check_output(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path, "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"]
    )
    with Image.open(io.BytesIO(raw)) as im:
        rgb = im.convert("RGB")
        return rgb.getpixel((rgb.width // 2, rgb.height // 2))


class TestParallelAssemble(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sd_pasm_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_select_encoder_priority_and_probe_fallback(self):
        self.assertEqual(
            parallel_assemble.select_video_encoder("auto", {"libx264", "h264_nvenc"}, probe_fn=lambda _c: True),
            "h264_nvenc",
        )
        # 硬件编码可枚举但试编初始化失败时，auto 必须统一回退 libx264
        self.assertEqual(
            parallel_assemble.select_video_encoder("auto", {"libx264", "h264_videotoolbox"}, probe_fn=lambda _c: False),
            "libx264",
        )
        self.assertEqual(
            parallel_assemble.select_video_encoder("libx264", {"libx264", "h264_videotoolbox"}, probe_fn=lambda _c: True),
            "libx264",
        )

    def test_preflight_ffmpeg_reports_encoder_and_workers(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")
        status, detail = preflight.check_ffmpeg()
        self.assertEqual(status, "OK")
        self.assertIn("workers=", detail)

    def test_duplicate_shot_id_rejected(self):
        with self.assertRaises(ValueError):
            parallel_assemble.assemble_manifest(
                {"shots": [{"id": "S1", "input": "a.mp4"}, {"id": "S1", "input": "b.mp4"}]},
                os.path.join(self.tmp, "out.mp4"),
                os.path.join(self.tmp, "norm"),
            )

    def test_swap_same_size_same_mtime_invalidates_cache(self):
        """回归：不同路径或同路径替换为同大小、同 mtime 的新素材，必须使缓存失效。"""
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")

        red = os.path.join(self.tmp, "red.mp4")
        blue = os.path.join(self.tmp, "blue.mp4")
        _make_clip(red, "red", dur=0.5)
        _make_clip(blue, "blue", dur=0.5)
        target_sz = max(os.path.getsize(red), os.path.getsize(blue)) + 64
        _pad_mp4_free_box(red, target_sz)
        _pad_mp4_free_box(blue, target_sz)
        fixed_ts = 1700000000.0
        os.utime(red, (fixed_ts, fixed_ts))
        os.utime(blue, (fixed_ts, fixed_ts))

        norm_dir = os.path.join(self.tmp, "norm")
        out = os.path.join(self.tmp, "out.mp4")

        # 1. 初次装配红片
        m_red = {"width": 160, "height": 120, "fps": 24, "audio_rate": 44100, "shots": [{"id": "S1", "input": red, "start": 0.0, "end": 0.4}]}
        r1 = parallel_assemble.assemble_manifest(m_red, out, norm_dir, encoder_pref="libx264", workers=1)
        self.assertEqual(r1["cache_hits"], 0)
        rgb1 = _first_frame_rgb(out)
        self.assertGreater(rgb1[0], 180)

        # 2. 改路径为等大等 mtime 的蓝片 -> 必须失效
        m_blue = {"width": 160, "height": 120, "fps": 24, "audio_rate": 44100, "shots": [{"id": "S1", "input": blue, "start": 0.0, "end": 0.4}]}
        r2 = parallel_assemble.assemble_manifest(m_blue, out, norm_dir, encoder_pref="libx264", workers=1)
        self.assertEqual(r2["cache_hits"], 0)
        rgb2 = _first_frame_rgb(out)
        self.assertGreater(rgb2[2], 180)

        # 3. 同路径覆写回红片并强制对齐 mtime -> 仍必须因内容 SHA-256 变化而失效
        shutil.copyfile(red, blue)
        os.utime(blue, (fixed_ts, fixed_ts))
        r3 = parallel_assemble.assemble_manifest(m_blue, out, norm_dir, encoder_pref="libx264", workers=1)
        self.assertEqual(r3["cache_hits"], 0)
        rgb3 = _first_frame_rgb(out)
        self.assertGreater(rgb3[0], 180)

        # 4. 内容与参数不变 -> 命中缓存
        r4 = parallel_assemble.assemble_manifest(m_blue, out, norm_dir, encoder_pref="libx264", workers=1)
        self.assertEqual(r4["cache_hits"], 1)

    def test_mixed_voiced_and_silent_clips_pad_and_drop(self):
        """回归：有声与无声分镜混剪，pad 模式补静音轨、drop 模式统一弃音，均无损拼接且时长准确。"""
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")

        voiced = os.path.join(self.tmp, "voiced.mp4")
        silent = os.path.join(self.tmp, "silent.mp4")
        _make_clip(voiced, "green", size="160x120", dur=0.6, with_audio=True)
        _make_clip(silent, "yellow", size="200x150", dur=0.6, with_audio=False)

        manifest = {
            "width": 160, "height": 120, "fps": 24, "audio_rate": 44100,
            "shots": [
                {"id": "S01", "input": voiced, "start": 0.0, "end": 0.5, "gain_db": 0.0},
                {"id": "S02", "input": silent, "start": 0.0, "end": 0.5, "gain_db": 0.0},
            ],
        }
        out_pad = os.path.join(self.tmp, "pad.mp4")
        r_pad = parallel_assemble.assemble_manifest(
            manifest, out_pad, os.path.join(self.tmp, "norm_pad"), audio_mode="pad", workers=2
        )
        self.assertTrue(r_pad["stream_copy"])
        self.assertTrue(parallel_assemble.ffprobe_has_audio(out_pad))
        self.assertAlmostEqual(r_pad["duration_sec"], 1.0, delta=0.12)

        out_drop = os.path.join(self.tmp, "drop.mp4")
        r_drop = parallel_assemble.assemble_manifest(
            manifest, out_drop, os.path.join(self.tmp, "norm_drop"), audio_mode="drop", workers=2
        )
        self.assertFalse(parallel_assemble.ffprobe_has_audio(out_drop))
        self.assertAlmostEqual(r_drop["duration_sec"], 1.0, delta=0.12)

    def test_interrupted_publish_never_corrupts_prior_cache(self):
        """回归：红片缓存 -> 蓝片发布阶段 I/O 失败 -> 恢复红片，必须输出红片且正常重复运行命中缓存。"""
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")

        red = os.path.join(self.tmp, "red2.mp4")
        blue = os.path.join(self.tmp, "blue2.mp4")
        _make_clip(red, "red", dur=0.5)
        _make_clip(blue, "blue", dur=0.5)
        norm_dir = os.path.join(self.tmp, "norm_crash")
        out = os.path.join(self.tmp, "out_crash.mp4")

        m_red = {"width": 160, "height": 120, "fps": 24, "audio_rate": 44100, "shots": [{"id": "S1", "input": red, "start": 0.0, "end": 0.4}]}
        m_blue = {"width": 160, "height": 120, "fps": 24, "audio_rate": 44100, "shots": [{"id": "S1", "input": blue, "start": 0.0, "end": 0.4}]}

        r1 = parallel_assemble.assemble_manifest(m_red, out, norm_dir, encoder_pref="libx264", workers=1)
        self.assertEqual(r1["cache_hits"], 0)

        def fail_publish(_src: str, _dst: str):
            raise OSError("simulated crash during publish")

        with self.assertRaises(OSError):
            parallel_assemble.assemble_manifest(m_blue, out, norm_dir, encoder_pref="libx264", workers=1, publish_fn=fail_publish)

        # 恢复红片输入：命中红片内容寻址缓存且画面必为红色
        r_recover = parallel_assemble.assemble_manifest(m_red, out, norm_dir, encoder_pref="libx264", workers=1)
        self.assertEqual(r_recover["cache_hits"], 1)
        rgb = _first_frame_rgb(out)
        self.assertGreater(rgb[0], 180)
        self.assertLess(rgb[2], 50)

    def test_av_duration_mismatch_detected_and_trim_policy(self):
        """回归：1s 视频配 2s 音频默认报错防停帧，显式 trim-audio 后时长无停帧。"""
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")

        bad_clip = os.path.join(self.tmp, "v1_a2.mp4")
        sp.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=red:s=160x120:d=1.0:r=24",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0:sample_rate=44100",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", bad_clip,
            ],
            check=True,
        )
        ok_clip = os.path.join(self.tmp, "v1_a1.mp4")
        _make_clip(ok_clip, "blue", dur=1.0, with_audio=True)

        manifest = {
            "width": 160, "height": 120, "fps": 24, "audio_rate": 44100,
            "shots": [{"id": "S01", "input": bad_clip}, {"id": "S02", "input": ok_clip}],
        }
        with self.assertRaises(ValueError) as ctx:
            parallel_assemble.assemble_manifest(
                manifest, os.path.join(self.tmp, "err.mp4"), os.path.join(self.tmp, "n_err"), encoder_pref="libx264", workers=1
            )
        self.assertIn("S01", str(ctx.exception))

        out_trim = os.path.join(self.tmp, "trim.mp4")
        res = parallel_assemble.assemble_manifest(
            manifest, out_trim, os.path.join(self.tmp, "n_trim"),
            encoder_pref="libx264", av_mismatch="trim-audio", workers=2,
        )
        self.assertAlmostEqual(res["duration_sec"], 2.0, delta=0.15)

        # 收紧 av_tolerance（1.2 -> 0.25）时不得误命中旧缓存
        norm_tol = os.path.join(self.tmp, "n_tol")
        m_one = {"width": 160, "height": 120, "fps": 24, "audio_rate": 44100, "shots": [{"id": "S01", "input": bad_clip}]}
        parallel_assemble.assemble_manifest(
            m_one, os.path.join(self.tmp, "tol_ok.mp4"), norm_tol, encoder_pref="libx264", av_tolerance=1.2, workers=1
        )
        with self.assertRaisesRegex(ValueError, "S01"):
            parallel_assemble.assemble_manifest(
                m_one, os.path.join(self.tmp, "tol_fail.mp4"), norm_tol, encoder_pref="libx264", av_tolerance=0.25, workers=1
            )

    def test_reversed_and_overrun_cuts_rejected_preserving_prior_output(self):
        """回归：倒序区间（0.8->0.2）与越界区间（0->2 on 1s clip）必须报错并保留旧成片。"""
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")

        clip = os.path.join(self.tmp, "one_sec.mp4")
        _make_clip(clip, "red", dur=1.0, with_audio=False)
        out = os.path.join(self.tmp, "prior.mp4")
        with open(out, "wb") as fh:
            fh.write(b"prior export")

        for start, end in ((0.8, 0.2), (0.0, 2.0)):
            m = {"width": 160, "height": 120, "fps": 24, "shots": [{"id": "S01", "input": clip, "start": start, "end": end}]}
            with self.assertRaisesRegex(ValueError, "S01"):
                parallel_assemble.assemble_manifest(
                    m, out, os.path.join(self.tmp, "norm_bad"), encoder_pref="libx264", workers=1
                )
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), b"prior export")


if __name__ == "__main__":
    unittest.main()
