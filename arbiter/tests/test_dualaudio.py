"""Dual-audio anime against fake Sonarr, SABnzbd and ffprobe."""
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from arbiter import releases  # noqa: E402
from arbiter.clients import ApiError  # noqa: E402
from arbiter.dualaudio import DualAudio, langs_of  # noqa: E402
from arbiter.profile import DEFAULTS  # noqa: E402
from arbiter.state import State  # noqa: E402


def rel(title, langs=("Japanese",), eps=(1,), full=False, rejections=(), formats=(), size=1.4e9, season=1):
    return {"title": title, "guid": title, "indexerId": 3, "protocol": "usenet", "size": size,
            "languages": [{"name": x} for x in langs], "mappedSeriesId": 7, "mappedSeasonNumber": season,
            "mappedEpisodeNumbers": list(eps), "fullSeason": full, "rejected": bool(rejections),
            "rejections": list(rejections), "customFormats": [{"name": x} for x in formats],
            "quality": {"quality": {"resolution": 1080}}, "downloadUrl": "http://p/dl?apikey=x",
            "releaseWeight": 0}


class Sonarr:
    def __init__(self, audio=("jpn",), monitored=None, original="Japanese"):
        self.audio = list(audio)
        self.monitored = monitored or [True] * len(self.audio)
        self.original = original
        self.results, self.posts, self.searches, self.deleted = [], [], [], []
        self.ids, self.puts = {}, []

    def get(self, path):
        if path == "/series":
            return [{"id": 7, "title": "Show", "path": "/media/Anime-Show/Show (2020)", "monitored": True,
                     "originalLanguage": {"name": self.original}},
                    {"id": 8, "title": "Cartoon", "path": "/media/Cartoon-Show/Cartoon",
                     "originalLanguage": {"name": "Japanese"}}]
        if path.startswith("/episodefile"):
            return [{"id": self.ids.get(n, 100 + n), "quality": {"quality": {"name": "Bluray-1080p"}}, "path": "/media/Anime-Show/Show (2020)/Season 1/E%02d.mkv" % (n + 1),
                     "mediaInfo": {"audioLanguages": a, "runTime": "23:40"}} for n, a in enumerate(self.audio)]
        return [{"id": 200 + n, "seasonNumber": 1, "episodeNumber": n + 1,
                 "episodeFileId": self.ids.get(n, 100 + n),
                 "title": "Ep %d" % (n + 1), "monitored": self.monitored[n], "airDateUtc": "2020-01-01T00:00:00Z"}
                for n in range(len(self.audio))]

    def search(self, path):
        self.searches.append(path)
        return self.results

    def post(self, path, body):
        self.posts.append((path, body))

    def put(self, path, body):
        self.puts.append((path, body))

    def delete(self, path):
        self.deleted.append(path)

    def parse(self, name):
        n = int(name.split("E")[1][:2])
        return {"series": {"id": 7}, "episodes": [{"id": 199 + n}]}


class Sab:
    def __init__(self):
        self.added, self.slots = [], []

    def add_nzb(self, data, name, category):
        self.added.append((name, category))
        return "nzo%d" % len(self.added)

    def api(self, **kw):
        return {"history": {"slots": self.slots}}


def probe_with(audio, subs=(), seconds=1420):
    streams = [{"codec_type": "audio", "tags": {"language": a}} for a in audio]
    streams += [{"codec_type": "subtitle", "tags": {"language": s}} for s in subs]
    return lambda path: {"streams": streams, "format": {"duration": str(seconds)}}


class Base(unittest.TestCase):
    def make(self, sonarr, probe=None, **cfg):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        conf = dict(DEFAULTS["dualaudio"], enabled=True, mode="fetch", uid=os.getuid(), gid=os.getgid(),
                    second_root=os.path.join(self.tmp, "second"), recycle_root=os.path.join(self.tmp, "bin"),
                    sab_done=os.path.join(self.tmp, "done"),
                    write_roots={"/media/Anime-Show": os.path.join(self.tmp, "lib")}, **cfg)
        os.makedirs(conf["second_root"])
        os.makedirs(conf["sab_done"])
        os.makedirs(conf["recycle_root"])
        season = os.path.join(self.tmp, "lib", "Show (2020)", "Season 1")
        os.makedirs(season)
        for n in range(len(sonarr.audio)):
            with open(os.path.join(season, "E%02d.mkv" % (n + 1)), "w") as h:
                h.write("old %d" % (n + 1))
        prof = {"dualaudio": conf, "audit": {"roots": {"sonarr": {"anime": "/media/Anime-Show"}}}}
        self.sonarr, self.sab = sonarr, Sab()
        self.da = DualAudio(prof, State(self.tmp), {"sonarr": sonarr, "sabnzbd": self.sab},
                            probe=probe or probe_with(["eng"]), get=lambda url: b"<nzb/>", free=lambda p: 1e12)
        self.da.sleep = lambda seconds: None
        return self.da

    def finish_download(self, files=("video.S01E01.mkv",)):
        """SAB finishes the last added job."""
        name = self.sab.added[-1][0]
        folder = os.path.join(self.da.cfg["sab_done"], "arbiter-anime", name)
        os.makedirs(folder)
        for f in files:
            with open(os.path.join(folder, f), "w") as h:
                h.write("x")
        self.sab.slots = [{"nzo_id": "nzo%d" % len(self.sab.added), "status": "Completed",
                           "storage": "/data/done/arbiter-anime/" + name}]
        return folder


class TestClaims(unittest.TestCase):
    def test_what_a_release_claims(self):
        self.assertEqual(releases.claim(rel("Show S01E01 Dual Audio 1080p")), "dual")
        self.assertEqual(releases.claim(rel("Show S01E01 1080p", ["English", "Japanese"])), "dual")
        self.assertEqual(releases.claim(rel("Show S01E01 English Dub 1080p", ["English"])), "eng")
        self.assertEqual(releases.claim(rel("[Subs] Show - 01 (1080p)")), "jpn")
        self.assertIsNone(releases.claim(rel("Show S01E01 German Dubbed", ["German"])))
        self.assertIsNone(releases.claim(rel("Show S01E01", [])))

    def test_DUAL_in_another_language_is_not_dual(self):
        self.assertIsNone(releases.claim(rel("Show S01E01 DUAL-OLYMPUS", ["Japanese", "Portuguese (Brazil)"])))
        self.assertIsNone(releases.claim(rel("Show S01E01 Dual Audio", ["Japanese", "Italian"])))
        self.assertEqual(releases.claim(rel("Show S01E01 MULTi DUAL", ["Japanese", "English", "German"])), "dual")

    def test_Another_season_in_the_title_is_not_this_episode(self):
        item = {"app": "sonarr", "series_id": 7, "season": 1, "episode": 1}
        self.assertFalse(releases.covers(rel("[Rurni] Show Season 3 Episode 01 (Dual Audio)"), item))
        self.assertFalse(releases.covers(rel("Show.S03E01.Dual.Audio"), item))
        self.assertTrue(releases.covers(rel("Show.S01E01.BDRip"), item))
        self.assertTrue(releases.covers(rel("[Subs] Show - 01"), item))

    def test_Dual_never_lowers_the_resolution(self):
        item = {"app": "sonarr", "series_id": 7, "season": 1, "episode": 1, "resolution": 1080}
        low = rel("Show S01E01 Dual Audio")
        low["quality"]["quality"]["resolution"] = 720
        limits = {"blocked_formats": set(), "bad_titles": set(), "max_resolution": 1080}
        self.assertIsNone(releases.pick_dual([low], item, **limits))

    def test_A_much_smaller_dual_release_is_refused(self):
        item = {"app": "sonarr", "series_id": 7, "season": 1, "episode": 1, "size": 1.5e9}
        limits = {"blocked_formats": set(), "bad_titles": set(), "max_resolution": 1080}
        small = rel("Show S01E01 Dual Audio", size=0.46e9)
        self.assertIsNone(releases.pick_dual([small], item, 0.5, **limits))
        self.assertIsNotNone(releases.pick_dual([small], item, 0, **limits))

    def test_file_languages(self):
        self.assertEqual(langs_of({"audioLanguages": "jpn/eng"}), {"jpn", "eng"})
        self.assertIsNone(langs_of({"audioLanguages": ""}))
        self.assertIsNone(langs_of({"audioLanguages": "und/jpn"}))


class TestDualAudio(Base):
    def test_Dual_release_goes_through_Sonarr(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 English Dub", ["English"]), rel("Show S01E01 Dual Audio")]
        self.make(s).run_once()
        self.assertEqual(s.posts, [("/release", {"guid": "Show S01E01 Dual Audio", "indexerId": 3})])
        self.assertEqual(len(self.da.jobs()[0]["files"]), 1, "the old file is kept first")
        self.assertEqual(self.sab.added, [])

    def test_Second_copy_is_downloaded_checked_placed_and_later_recycled(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 English Dub", ["English"],
                         rejections=["Existing file on disk has a equal or higher Custom Format score: 100"])]
        da = self.make(s)
        da.run_once()
        self.assertEqual(self.sab.added[0][1], "arbiter-anime")
        self.assertEqual(s.posts, [])
        folder = self.finish_download()
        da.run_once()
        dest = os.path.join(da.cfg["second_root"], "shows", "Show (2020)", "Season 1",
                            "Show - S01E01 - Ep 1 [English audio].mkv")
        self.assertTrue(os.path.exists(dest))
        self.assertFalse(os.path.exists(folder))
        self.assertTrue(os.path.isdir(os.path.dirname(folder)), "the category folder stays")
        self.assertEqual(da.summary["two_copies"], 1)
        self.assertEqual(da.jobs(), [])
        s.audio = ["jpn/eng"]
        da.run_once()
        self.assertFalse(os.path.exists(dest))
        self.assertTrue(os.path.isdir(os.path.join(da.cfg["second_root"], "shows")))
        self.assertEqual(len(os.listdir(os.path.join(da.cfg["recycle_root"], time.strftime("%Y-%m-%d")))), 1)

    def test_Wrong_language_is_thrown_away_and_not_grabbed_again(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 English Dub", ["English"])]
        da = self.make(s, probe=probe_with(["por", "jpn"]))
        da.run_once()
        self.finish_download()
        da.run_once()
        self.assertEqual(da.seconds(), {})
        da.state.q("DELETE FROM dual_searched")
        da.run_once()
        self.assertEqual(len(self.sab.added), 1)

    def test_Japanese_copy_needs_English_subtitles(self):
        s = Sonarr(audio=["eng"])
        s.results = [rel("[Subs] Show - 01")]
        da = self.make(s, probe=probe_with(["jpn"]))
        da.run_once()
        self.finish_download()
        da.run_once()
        self.assertEqual(da.seconds(), {})

    def test_Unmonitored_other_languages_and_cartoons_are_left_alone(self):
        for s in (Sonarr(monitored=[False]), Sonarr(original="English"), Sonarr(audio=["jpn/eng"])):
            self.make(s).run_once()
            self.assertEqual(s.searches, [])

    def test_Sonarr_blocks_are_kept(self):
        s = Sonarr()
        s.results = [rel("Show Dual Audio AV1", formats=["AV1"]),
                     rel("Show English Dub", ["English"], rejections=["Release is blocklisted"])]
        self.make(s).run_once()
        self.assertEqual((s.posts, self.sab.added), ([], []))

    def test_Limit_on_downloads_at_once_and_English_first(self):
        s = Sonarr(audio=["eng", "jpn", "jpn", "jpn"])
        s.results = [rel("Show S01E%02d English Dub" % n, ["English"], eps=[n]) for n in (2, 3, 4)]
        s.results += [rel("[Subs] Show - 01", eps=[1])]
        da = self.make(s, max_active=2, season_search_from=10)
        s.search = lambda path: s.results
        da.run_once()
        self.assertEqual(len(self.sab.added), 2)
        self.assertNotIn("arbiter-ep-200-", self.sab.added[0][0] + self.sab.added[1][0])

    def test_Season_pack_keeps_only_the_missing_episodes(self):
        s = Sonarr(audio=["jpn", "jpn", "jpn", "jpn/eng"])
        s.results = [rel("Show S01 English Dub", ["English"], eps=(), full=True, size=6e9)]
        da = self.make(s, season_search=True)
        da.run_once()
        self.assertEqual(len(self.sab.added), 1)
        self.finish_download(["Show.S01E%02d.mkv" % n for n in range(1, 5)])
        da.run_once()
        self.assertEqual(sorted(da.seconds()), ["ep:200", "ep:201", "ep:202"])

    def test_Report_and_preview_grab_nothing(self):
        for mode, searched in (("report", 0), ("preview", 1)):
            s = Sonarr()
            s.results = [rel("Show S01E01 Dual Audio")]
            da = self.make(s)
            da.cfg["mode"] = mode
            da.run_once()
            self.assertEqual((len(s.searches), s.posts, self.sab.added), (searched, [], []))
            da.cfg["mode"] = "fetch"
            da.run_once()
            self.assertEqual(len(s.posts), 1, "a preview must not hold back the fetch")

    def test_A_failed_download_is_retried_and_not_marked_bad(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 English Dub", ["English"])]
        da = self.make(s)

        def refused(url):
            raise OSError("Forbidden")
        da.get = refused
        da.run_once()
        self.assertEqual(da.state.q("SELECT COUNT(*) FROM dual_bad", one=True)[0], 0)
        due = da.waiting()["ep:200"] - time.time()
        self.assertTrue(0 < due <= 6 * 3600, due)
        da.get = lambda url: b"<nzb/>"
        da.state.q("UPDATE dual_searched SET at=0")
        da.run_once()
        self.assertEqual(len(self.sab.added), 1)

    def test_A_release_that_says_Dub_wins(self):
        item = {"app": "sonarr", "series_id": 7, "season": 1, "episode": 1}
        limits = {"blocked_formats": set(), "bad_titles": set(), "max_resolution": 1080}
        picked = releases.pick_single([rel("Show.S01E01.WEBRip-iVy", ["English"], size=2e8),
                                       rel("Show S01E01 [English Dub]", ["English"], size=3e8)],
                                      item, "eng", 4e9, **limits)
        self.assertEqual(picked["title"], "Show S01E01 [English Dub]")

    def replaced(self, new_audio, old_audio=("jpn",), subs=("eng",)):
        """A dual grab, then Sonarr swaps the file for one with `new_audio`."""
        s = Sonarr()
        s.results = [rel("Show S01E01 Dual Audio")]
        da = self.make(s)

        def probe(path):
            with open(path) as h:
                new = h.read().startswith("new")
            return probe_with(new_audio if new else old_audio, subs)(path)
        da.probe = probe
        da.run_once()
        self.episode = os.path.join(self.tmp, "lib", "Show (2020)", "Season 1", "E01.mkv")
        with open(self.episode, "w") as h:
            h.write("new file")
        s.ids[0] = 500
        s.results = []
        da.run_once()
        self.assertEqual(da.jobs(), [])
        with open(self.episode) as h:
            return s, da, h.read()

    def test_A_fake_dual_release_is_undone(self):
        s, da, content = self.replaced(["por", "eng"])          # lost Japanese
        self.assertEqual(content, "old 1")
        self.assertEqual(s.deleted, ["/episodefile/500"])
        self.assertIn(("/command", {"name": "RescanSeries", "seriesId": 7}), s.posts)
        self.assertEqual(s.puts, [("/episodefile/bulk", [{"quality": {"quality": {"name": "Bluray-1080p"}},
                                                          "id": 500}])])
        self.assertEqual([t for t, in da.state.q("SELECT title FROM dual_bad")], ["Show S01E01 Dual Audio"])

    def test_An_old_file_is_still_put_back_after_switching_to_preview(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 Dual Audio")]
        da = self.make(s)
        da.run_once()
        episode = os.path.join(self.tmp, "lib", "Show (2020)", "Season 1", "E01.mkv")
        os.remove(episode)
        s.audio = []                                        # Sonarr deleted it, nothing came
        da.cfg["mode"], da.cfg["job_timeout_hours"] = "preview", 0
        da.run_once()
        with open(episode) as h:
            self.assertEqual(h.read(), "old 1")

    def test_A_one_language_replacement_is_undone_even_if_nothing_was_lost(self):
        # our pick failed and Sonarr imported another Japanese-only file over a better one
        s, da, content = self.replaced(["jpn"])
        self.assertEqual(content, "old 1")

    def test_A_second_copy_stays_when_the_listing_is_wrong(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 English Dub", ["English"])]
        da = self.make(s)
        da.run_once()
        self.finish_download()
        da.run_once()
        s.audio = ["jpn/eng"]                     # the listing says dual; the file on disk does not
        da.probe = probe_with(["jpn"], ["eng"])
        da.run_once()
        self.assertEqual(list(da.seconds()), ["ep:200"])

    def test_A_real_dual_release_keeps_the_old_file_in_the_recycle_folder(self):
        s, da, content = self.replaced(["jpn", "eng"])
        self.assertEqual((content, s.deleted), ("new file", []))
        day = os.path.join(da.cfg["recycle_root"], time.strftime("%Y-%m-%d"))
        self.assertEqual(os.listdir(day), ["E01.mkv"])
        self.assertEqual(os.listdir(os.path.join(da.cfg["recycle_root"], "keeping")), [])

    def test_Without_a_way_to_keep_the_old_file_nothing_is_grabbed(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 Dual Audio")]
        da = self.make(s)
        da.cfg["write_roots"] = {}
        da.run_once()
        self.assertEqual((s.posts, da.jobs()), ([], []))

    def test_A_failed_search_moves_on_and_is_not_first_again(self):
        s = Sonarr(audio=["jpn", "jpn", "jpn"])
        da = self.make(s)

        def search(path):
            s.searches.append(path)
            if path.endswith("=200"):
                raise ApiError("timed out")
            return []
        s.search = search
        da.run_once()
        self.assertEqual(s.searches, ["/release?episodeId=%d" % n for n in (200, 201, 202)])
        da.run_once()
        self.assertEqual(len(s.searches), 3)

    def test_Only_narrows_what_is_searched(self):
        s = Sonarr(audio=["jpn", "jpn"])
        self.make(s, only=["show s01e02"]).run_once()
        self.assertEqual(s.searches, ["/release?episodeId=201"])

    def test_No_grab_when_the_disk_is_low(self):
        s = Sonarr()
        s.results = [rel("Show S01E01 Dual Audio")]
        da = self.make(s)
        da.free = lambda p: 100e9
        da.run_once()
        self.assertEqual(s.posts, [])


if __name__ == "__main__":
    unittest.main()
