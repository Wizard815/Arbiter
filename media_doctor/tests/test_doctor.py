"""
Breaks small test files on purpose and checks that Media Doctor finds and
fixes them. Needs ffmpeg and ffprobe with libx264.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import doctor  # noqa: E402

doctor.Log.quiet = True
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _have_cuda():
    if not HAVE_FFMPEG:
        return False
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-init_hw_device", "cuda",
                        "-f", "lavfi", "-i", "nullsrc", "-t", "0.1", "-f", "null", "-"],
                       capture_output=True)
    return r.returncode == 0


HAVE_CUDA = _have_cuda()


def ff(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y"] + list(args), check=True)


def cut(src, dst, fraction):
    with open(src, "rb") as f:
        data = f.read()
    with open(dst, "wb") as f:
        f.write(data[: int(len(data) * fraction)])


def scribble(path, spots, seed=1):
    rnd = random.Random(seed)
    n = os.path.getsize(path)
    with open(path, "r+b") as f:
        for _ in range(spots):
            f.seek(rnd.randint(n // 5, n - 2000))
            f.write(bytes(rnd.getrandbits(8) for _ in range(64)))


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class TestDoctor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="media-doctor-")
        cls.good = cls.p("good.mkv")
        ff("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-f", "lavfi",
           "-i", "sine=f=440:sample_rate=48000", "-t", "20", "-c:v", "libx264",
           "-preset", "veryfast", "-c:a", "aac", "-shortest", cls.good)
        cls.good_mp4 = cls.p("good.mp4")
        ff("-i", cls.good, "-c", "copy", "-movflags", "+faststart", cls.good_mp4)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    @classmethod
    def p(cls, name):
        return os.path.join(cls.dir, name)

    def cfg(self, **kw):
        c = dict(doctor.DEFAULTS)
        c.update(kw)
        return c

    def fix(self, src, **kw):
        out = src + ".fixed" + os.path.splitext(src)[1]
        report = doctor.run(src, out, self.cfg(**kw), src + ".json")
        with open(src + ".json") as f:
            self.assertEqual(json.load(f)["status"], report["status"])
        return report, out

    def kinds(self, report):
        return {f["kind"] for f in report["findings"]}

    def test_Doctor_clean_file_is_left_alone(self):
        report, out = self.fix(self.good)
        self.assertEqual(report["status"], "clean")
        self.assertFalse(os.path.exists(out))

    def test_Doctor_corrupt_streams_are_reencoded(self):
        src = self.p("corrupt.mkv")
        shutil.copy(self.good, src)
        scribble(src, 40)
        report, out = self.fix(src)
        self.assertIn("corrupt", self.kinds(report))
        self.assertEqual(report["status"], "fixed", report.get("attempts"))
        self.assertTrue(report["attempts"][0]["plan"]["reencode"])
        info, check, findings = doctor.examine(out, self.cfg())
        self.assertEqual([f for f in findings if f["kind"] in doctor.SERIOUS], [])

    def test_Doctor_truncated_mkv_is_remuxed_not_reencoded(self):
        src = self.p("trunc.mkv")
        cut(self.good, src, 0.6)
        report, out = self.fix(src)
        self.assertIn("truncated", self.kinds(report))
        self.assertEqual(report["status"], "fixed")
        self.assertEqual(report["attempts"][0]["plan"]["reencode"], [])
        info = doctor.probe(out, self.cfg())
        self.assertLess(doctor.media_duration(info), 15)  # the index tells the truth now

    def test_Doctor_truncated_faststart_mp4_is_fixed(self):
        src = self.p("trunc.mp4")
        cut(self.good_mp4, src, 0.6)
        report, _ = self.fix(src)
        self.assertEqual(report["status"], "fixed")

    def test_Doctor_mp4_without_moov_is_unfixable(self):
        src = self.p("nomoov.mp4")
        ff("-i", self.good, "-c", "copy", self.p("plain.mp4"))  # moov at the end
        cut(self.p("plain.mp4"), src, 0.6)
        report, out = self.fix(src)
        self.assertEqual(report["status"], "unfixable")
        self.assertIn("moov", report["plan"]["why_not"])
        self.assertFalse(os.path.exists(out))

    def test_Doctor_bad_timestamps_escalate_to_cfr_reencode(self):
        src = self.p("ts_bad.ts")
        ff("-i", self.good, "-c", "copy", "-bsf:v",
           "setts=ts=if(between(N\\,100\\,150)\\,TS-6000\\,TS)", "-f", "mpegts", src)
        report, out = self.fix(src)
        self.assertIn("timestamps", self.kinds(report))
        self.assertEqual(report["status"], "fixed", report["attempts"])
        self.assertEqual(len(report["attempts"]), 2)

    def test_Doctor_long_subtitle_is_not_a_cut(self):
        # A/V streams without their own length, subtitles 15s past the end
        srt = self.p("long.srt")
        with open(srt, "w") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\nhi\n\n2\n00:00:34,000 --> 00:00:35,000\nbye\n")
        src = self.p("long-sub.mkv")
        ff("-i", self.good, "-i", srt, "-map", "0", "-map", "1", "-c", "copy", "-c:s", "srt",
           "-map_metadata", "-1", "-fflags", "+bitexact", src)
        info, check, findings = doctor.examine(src, self.cfg())
        self.assertNotIn("truncated", {f["kind"] for f in findings}, findings)
        cut(self.good, self.p("cut-sub.mkv"), 0.6)
        info, check, findings = doctor.examine(self.p("cut-sub.mkv"), self.cfg())
        self.assertIn("truncated", {f["kind"] for f in findings})

    def test_Doctor_still_picture_stream_is_not_a_cut(self):
        # an mjpeg still stored as a plain video stream (not marked cover art)
        pic, src = self.p("still-pic.mkv"), self.p("still.mkv")
        ff("-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", "-c:v", "mjpeg", pic)
        ff("-i", self.good, "-i", pic, "-map", "0", "-map", "1", "-c", "copy", src)
        info, check, findings = doctor.examine(src, self.cfg())
        self.assertTrue(any(doctor.is_still(s) for s in info["streams"]))
        self.assertEqual([f for f in findings if f["kind"] in doctor.SERIOUS], [], findings)
        self.assertGreater(check["decoded"], 19)
        if self.cfg().get("hwaccel") == "cuda" and HAVE_CUDA:
            self.assertEqual(check["decoder"], "gpu")

    def test_Doctor_report_only_does_not_write(self):
        src = self.p("corrupt2.mkv")
        shutil.copy(self.good, src)
        scribble(src, 20, seed=2)
        report, out = self.fix(src, fix=False)
        self.assertEqual(report["status"], "issues_found")
        self.assertFalse(os.path.exists(out))

    def test_Doctor_quick_check_reads_pieces(self):
        long = self.p("long.mkv")
        ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine",
           "-t", "200", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", long)
        info, check, findings = doctor.examine(long, self.cfg(check="quick"))
        self.assertEqual(check["mode"], "quick")
        self.assertEqual(findings, [])
        cut(long, self.p("long_cut.mkv"), 0.5)
        info, check, findings = doctor.examine(self.p("long_cut.mkv"), self.cfg(check="quick"))
        self.assertIn("truncated", {f["kind"] for f in findings})


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class TestGpu(TestDoctor):
    """GPU first, CPU as backup. Without a GPU the fallback is what runs.

    Inherits every TestDoctor case, so the fixes also run through the GPU path."""

    def cfg(self, **kw):
        kw.setdefault("hwaccel", "cuda")
        return super().cfg(**kw)

    def test_Gpu_suits_only_codecs_nvdec_decodes(self):
        v = lambda c, f, **d: {"codec_type": "video", "codec_name": c, "pix_fmt": f, "disposition": d}
        a = {"codec_type": "audio", "codec_name": "dts"}
        self.assertTrue(doctor.gpu_suits({"streams": [v("h264", "yuv420p"), a]}))
        self.assertTrue(doctor.gpu_suits({"streams": [v("hevc", "yuv420p10le"), v("mjpeg", "yuvj444p", attached_pic=1)]}))
        self.assertFalse(doctor.gpu_suits({"streams": [v("av1", "yuv420p")]}))
        self.assertFalse(doctor.gpu_suits({"streams": [v("h264", "yuv420p10le")]}))
        self.assertFalse(doctor.gpu_suits({"streams": [a]}))

    def test_Gpu_clean_file_is_checked_on_the_gpu(self):
        info, check, findings = doctor.examine(self.good, self.cfg(hwaccel="cuda"))
        self.assertEqual(check["decoder"], "gpu" if HAVE_CUDA else "cpu (gpu failed)")
        self.assertEqual([f for f in findings if f["kind"] in doctor.SERIOUS], [])

    def test_Gpu_missing_device_falls_back_to_cpu(self):
        old = os.environ.get("CUDA_VISIBLE_DEVICES")
        os.environ["CUDA_VISIBLE_DEVICES"] = "99"
        try:
            info, check, findings = doctor.examine(self.good, self.cfg(hwaccel="cuda"))
        finally:
            if old is None:
                del os.environ["CUDA_VISIBLE_DEVICES"]
            else:
                os.environ["CUDA_VISIBLE_DEVICES"] = old
        self.assertEqual(check["decoder"], "cpu (gpu failed)")
        self.assertTrue(check["gpu_failed"])
        self.assertEqual([f for f in findings if f["kind"] in doctor.SERIOUS], [])

    def test_Gpu_problems_are_confirmed_on_the_cpu(self):
        src = self.p("gpu-corrupt.mkv")
        shutil.copy(self.good, src)
        scribble(src, 40)
        info, check, findings = doctor.examine(src, self.cfg(hwaccel="cuda"))
        self.assertIn("corrupt", {f["kind"] for f in findings})
        self.assertIn(check["decoder"], ("gpu, confirmed on cpu", "cpu (gpu failed)"))

    def test_Gpu_cut_file_is_not_decoded_twice(self):
        cut(self.good, self.p("gpu-cut.mkv"), 0.6)
        info, check, findings = doctor.examine(self.p("gpu-cut.mkv"), self.cfg())
        self.assertIn("truncated", {f["kind"] for f in findings})
        if HAVE_CUDA:
            self.assertEqual(check["decoder"], "gpu")


class TestClassify(unittest.TestCase):
    def test_Classify_lines(self):
        cases = {
            "[h264 @ 0x55] error while decoding MB 12 19, bytestream -10": "corrupt",
            "[matroska,webm @ 0x55] File ended prematurely": "truncated",
            "[null @ 0x5] Application provided invalid, non monotonically increasing dts to muxer": "timestamps",
            "[aac @ 0x5] Guessed Channel Layout for Input Stream #0.1 : stereo": None,
            "Could not find codec parameters for stream 2 (Audio: none)": "broken_stream",
        }
        for line, want in cases.items():
            self.assertEqual(doctor.classify(line), want, line)

    def test_Classify_streams_and_repeats(self):
        t = doctor.Tally({"h264": [0], "aac": [1, 2]})
        t.feed("[vist#0:0/h264 @ 0x1] corrupt decoded frame")
        t.feed("    Last message repeated 4 times")
        t.feed("[aac @ 0x2] channel element 2.15 is not allocated")
        counts = {(f["kind"], f["stream"]): f["count"] for f in t.as_list()}
        self.assertEqual(counts[("corrupt", 0)], 5)
        self.assertEqual(counts[("corrupt", 1)], 1)
        self.assertEqual(counts[("corrupt", 2)], 1)


class TestFalseAlarms(unittest.TestCase):
    def test_Subtitle_and_font_complaints_are_not_broken_streams(self):
        t = doctor.Tally({"h264": [0]}, non_av={3, 46})
        t.feed("[matroska,webm @ 0x5] Could not find codec parameters for stream 3 "
               "(Subtitle: hdmv_pgs_subtitle (pgssub)): unspecified size")
        t.feed("[matroska,webm @ 0x5] Unsupported codec with id 98304 for input stream 46")
        self.assertEqual(t.as_list(), [])
        t.feed("[matroska,webm @ 0x5] Could not find codec parameters for stream 1 (Audio: none)")
        self.assertEqual([f["kind"] for f in t.as_list()], ["broken_stream"])

    def test_Probe_warnings_about_subtitles_are_ignored(self):
        info = {"ok": True, "error": None, "format": {"duration": "60"},
                "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                            {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000"},
                            {"index": 2, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"}],
                "warnings": ["Could not find codec parameters for stream 2 (Subtitle: hdmv_pgs_subtitle): unspecified size"]}
        self.assertEqual(doctor.probe_findings(info), [])

    def test_Reference_errors_after_a_seek_are_not_corruption(self):
        t = doctor.Tally({"h264": [0]})
        t.after_seek = True
        t.feed("[h264 @ 0x56] mmco: unref short failure")
        self.assertEqual(t.as_list(), [])
        t.after_seek = False
        t.feed("[h264 @ 0x56] mmco: unref short failure")
        self.assertEqual([f["kind"] for f in t.as_list()], ["corrupt"])

    def test_Video_without_audio_is_reported(self):
        info = {"ok": True, "error": None, "format": {"duration": "60"}, "warnings": [],
                "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "width": 640, "height": 360}]}
        self.assertEqual([f["kind"] for f in doctor.probe_findings(info)], ["no_audio"])


class TestExclude(unittest.TestCase):
    def test_Plain_name_matches_a_folder_anywhere(self):
        pats = "_original, _broken"
        self.assertTrue(doctor.is_excluded("/library/show/_original/X/Season 1/a.mkv", pats))
        self.assertTrue(doctor.is_excluded("/library/show/X/_Broken/a.mkv", pats))
        self.assertFalse(doctor.is_excluded("/library/show/X_original/a.mkv", pats))
        self.assertFalse(doctor.is_excluded("/library/show/Golden Kamuy/Season 2/a.mkv", pats))

    def test_Globs_match_the_whole_path(self):
        self.assertTrue(doctor.is_excluded("/library/movie/A (2001)/Extras/b.mkv", "*/extras/*"))
        self.assertTrue(doctor.is_excluded("/library/movie/A (2001)/a.mkv", "/library/movie/"))
        self.assertTrue(doctor.is_excluded("/library/movie/A/a.sample.mkv", "*.sample.mkv"))
        self.assertFalse(doctor.is_excluded("/library/show/A/a.mkv", "/library/movie/"))

    def test_Empty_or_list_settings(self):
        self.assertFalse(doctor.is_excluded("/library/x/a.mkv", ""))
        self.assertFalse(doctor.is_excluded("/library/x/a.mkv", None))
        self.assertTrue(doctor.is_excluded("/library/x/trailers/a.mkv", ["Trailers"]))
        self.assertEqual(doctor.exclude_patterns(" a ,\n b,, "), ["a", "b"])


class TestMemoryWatchdog(unittest.TestCase):
    """2026-12-11: one decode check grew to 116 GB and hung the server."""
    HOG = [sys.executable, "-c",
           "import time\nx = []\nfor _ in range(400):\n    x.append(bytearray(1 << 20)); time.sleep(0.005)\ntime.sleep(5)"]

    def test_stops_a_process_over_the_limit(self):
        with self.assertRaises(doctor.DecodeAborted) as cm:
            doctor.run_ffmpeg(self.HOG, 1, lambda line: None, max_mb=64)
        self.assertIn("RAM", str(cm.exception))

    def test_leaves_a_small_process_alone(self):
        rc, _ = doctor.run_ffmpeg([sys.executable, "-c", "pass"], 1, lambda line: None, max_mb=64)
        self.assertEqual(rc, 0)

    def test_killed_by_signal_is_not_a_result(self):
        cmd = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
        with self.assertRaises(doctor.DecodeAborted):
            doctor.run_ffmpeg(cmd, 1, lambda line: None, max_mb=0)




class NvencTest(unittest.TestCase):
    def test_GPU_encoder_replaces_x265_and_keeps_10_bit(self):
        cfg = dict(doctor.DEFAULTS, video_hwaccel="nvenc")
        args, enc = doctor.video_codec_args({"codec_name": "hevc", "pix_fmt": "yuv420p10le"}, 0, cfg,
                                            {"libx265", "hevc_nvenc"})
        self.assertEqual(enc, "hevc_nvenc")
        self.assertIn("p010le", args)
        self.assertNotIn("-crf:0", args)

    def test_CPU_when_the_GPU_encoder_is_missing(self):
        cfg = dict(doctor.DEFAULTS, video_hwaccel="nvenc")
        _, enc = doctor.video_codec_args({"codec_name": "h264", "pix_fmt": "yuv420p"}, 0, cfg, {"libx264"})
        self.assertEqual(enc, "libx264")


if __name__ == "__main__":
    unittest.main()
