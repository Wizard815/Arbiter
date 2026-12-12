"""python3 -m unittest discover -s tests -v   (from the arbiter/ folder)"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from arbiter import tracks  # noqa: E402


def a(lang, title=""):
    return {"codec_type": "audio", "tags": {"language": lang, "title": title}}


def s(lang, forced=False, title="", index=2):
    return {"codec_type": "subtitle", "index": index, "disposition": {"forced": int(forced)},
            "tags": {"language": lang, "title": title}}


V = {"codec_type": "video", "codec_name": "hevc"}
DV = {"codec_type": "video", "codec_name": "hevc", "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 8}]}


class TestTracks(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def vid(self, name):
        p = os.path.join(self.d, name)
        open(p, "w").close()
        return p

    def srt(self, video, suffix, n):
        p = os.path.splitext(video)[0] + suffix
        with open(p, "w") as f:
            for i in range(n):
                f.write("%d\n00:00:01,000 --> 00:00:02,000\nline\n\n" % (i + 1))

    def kinds(self, path, streams, dur=1440):
        return [k for k, _ in tracks.inspect(path, streams, dur)[1]]

    def test_Dolby_vision_is_seen(self):
        self.assertEqual(tracks.dolby_vision([DV]), (True, 8))
        self.assertEqual(tracks.dolby_vision([V]), (False, None))

    def test_Fake_dual_when_named_dual_but_japanese_only(self):
        p = self.vid("Show - S01E01 - [JA+EN] Title.mkv")
        self.assertIn("fake_dual", self.kinds(p, [V, a("jpn"), s("eng")]))

    def test_Dual_check_off_outside_anime(self):
        p = self.vid("Movie (2020) [JA+EN].mkv")
        self.assertNotIn("fake_dual", [k for k, _ in tracks.inspect(p, [V, a("jpn")], 5400, dual=False)[1]])

    def test_Real_dual_and_untagged_second_track_are_left_alone(self):
        p = self.vid("Show - S01E01 - Dual Audio.mkv")
        self.assertNotIn("fake_dual", self.kinds(p, [V, a("jpn"), a("eng"), s("eng")]))
        self.assertNotIn("fake_dual", self.kinds(p, [V, a("jpn"), a("und"), s("eng")]))

    def test_Forced_only_english_subs_on_foreign_audio(self):
        p = self.vid("Anime - S01E01.mkv")
        self.assertIn("forced_only_subs", self.kinds(p, [V, a("jpn"), s("eng", forced=True)]))
        self.assertNotIn("forced_only_subs", self.kinds(p, [V, a("jpn"), s("eng", forced=True), s("eng")]))
        self.assertNotIn("forced_only_subs", self.kinds(p, [V, a("eng"), s("eng", forced=True)]))

    def test_Short_full_sidecar_counts_as_forced(self):
        p = self.vid("Anime - S01E02.mkv")
        self.srt(p, ".en.srt", 12)  # 12 lines for 24 minutes: signs only
        k = self.kinds(p, [V, a("jpn")])
        self.assertIn("sub_looks_forced", k)
        self.assertIn("forced_only_subs", k)

    def test_Real_full_sidecar_is_fine(self):
        p = self.vid("Anime - S01E03.mkv")
        self.srt(p, ".en.srt", 300)
        self.srt(p, ".en.forced.srt", 10)
        self.assertEqual(self.kinds(p, [V, a("jpn")]), [])

    def test_Full_track_flagged_forced_is_wrongly_forced(self):
        p = self.vid("Arknights - S03E01.mkv")
        st = [V, a("jpn"), s("eng", forced=True, title="English", index=2)]
        self.assertEqual(tracks.needs_counts(st), [2])
        sm, probs = tracks.inspect(p, st, 1420, {2: 379})
        self.assertEqual([k for k, _ in probs], ["sub_wrongly_forced"])
        self.assertEqual(sm["wrongly_forced"], [2])
        # a real signs track keeps its flag and still means forced-only
        self.assertEqual(self.kinds(p, st, 1420) if False else
                         [k for k, _ in tracks.inspect(p, st, 1420, {2: 25})[1]], ["forced_only_subs"])
        signs = [V, a("jpn"), s("eng", forced=True, title="Signs & Songs", index=3)]
        self.assertNotIn("sub_wrongly_forced", [k for k, _ in tracks.inspect(p, signs, 1420, {3: 400})[1]])


if __name__ == "__main__":
    unittest.main()
