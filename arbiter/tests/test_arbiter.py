"""python3 -m unittest discover -s tests -v   (from the arbiter/ folder)"""
import os
import time
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "..", "media_doctor", "lib"))

from arbiter import governor  # noqa: E402
from arbiter.audit import classify, root_of, runtime_minutes  # noqa: E402

LIM = {"max_workers": 4, "cpu_percent": 60, "gpu_percent": 60, "vram_percent": 50, "calm_margin": 10,
       "calm_seconds": 60, "over_grace_seconds": 30, "vram_terminate_after_seconds": 180}


def w(i, idle=False, paused=False, start=0):
    return {"id": "Default-%d" % i, "idle": idle, "paused": paused, "start_time": str(start)}


class TestGovernor(unittest.TestCase):
    def test_Caps_slots_at_max_workers(self):
        st = governor.GovState()
        acts = governor.decide(0, {"cpu": 20, "gpu": 0, "vram": 0}, [w(0, idle=True)], 6, st, LIM)
        self.assertIn(("slots", 4), acts)

    def test_Over_limit_removes_idle_slots_then_pauses_newest(self):
        st = governor.GovState()
        ws = [w(0, start=10), w(1, start=20), w(2, idle=True), w(3, idle=True)]
        acts = governor.decide(100, {"cpu": 75, "gpu": 10, "vram": 10}, ws, 4, st, LIM)
        self.assertEqual(acts, [("slots", 2)])           # no pause yet: grace period
        acts = governor.decide(131, {"cpu": 75, "gpu": 10, "vram": 10}, ws, 2, st, LIM)
        self.assertEqual(acts, [("pause", "Default-1")])  # newest busy worker
        self.assertIn("Default-1", st.paused)

    def test_VRAM_over_for_long_terminates_a_paused_worker(self):
        st = governor.GovState(paused={"Default-0"})
        ws = [w(0, paused=True, start=5)]
        m = {"cpu": 10, "gpu": 5, "vram": 80}
        self.assertEqual(governor.decide(0, m, ws, 1, st, LIM), [])
        self.assertEqual(governor.decide(200, m, ws, 1, st, LIM), [("terminate", "Default-0")])

    def test_Calm_resumes_ours_first_then_adds_slots(self):
        st = governor.GovState(paused={"Default-1"})
        ws = [w(0, start=1), w(1, paused=True, start=2)]
        m = {"cpu": 20, "gpu": 10, "vram": 10}
        self.assertEqual(governor.decide(0, m, ws, 2, st, LIM), [])
        self.assertEqual(governor.decide(61, m, ws, 2, st, LIM), [("resume", "Default-1")])
        ws[1]["paused"] = False
        self.assertEqual(governor.decide(130, m, ws, 2, st, LIM), [("slots", 3)])

    def test_Near_the_limit_holds(self):
        st = governor.GovState()
        self.assertEqual(governor.decide(0, {"cpu": 55, "gpu": 0, "vram": 0}, [w(0)], 1, st, LIM), [])
        self.assertFalse(governor.scanning_allowed({"cpu": 55, "gpu": 0, "vram": 0}, LIM))
        self.assertTrue(governor.scanning_allowed({"cpu": 30, "gpu": None, "vram": None}, LIM))

    def test_Failed_terminate_keeps_the_worker_and_resumes_it_when_calm(self):
        st = governor.GovState(paused={"Default-0"})
        ws = [w(0, paused=True, start=5)]
        hot = {"cpu": 10, "gpu": 5, "vram": 80}
        governor.decide(0, hot, ws, 1, st, LIM)
        self.assertEqual(governor.decide(200, hot, ws, 1, st, LIM), [("terminate", "Default-0")])
        self.assertIn("Default-0", st.paused)        # the call may fail: still ours
        calm = {"cpu": 10, "gpu": 5, "vram": 10}
        governor.decide(300, calm, ws, 1, st, LIM)
        self.assertEqual(governor.decide(400, calm, ws, 1, st, LIM), [("resume", "Default-0")])

    def test_Failed_resume_is_tried_again(self):
        st = governor.GovState(paused={"Default-0"})
        ws = [w(0, paused=True)]
        calm = {"cpu": 10, "gpu": 0, "vram": 0}
        governor.decide(0, calm, ws, 1, st, LIM)
        self.assertEqual(governor.decide(61, calm, ws, 1, st, LIM), [("resume", "Default-0")])
        self.assertEqual(governor.decide(122, calm, ws, 1, st, LIM), [("resume", "Default-0")])
        ws[0]["paused"] = False                       # Unmanic shows it running again
        governor.decide(183, calm, ws, 1, st, LIM)
        self.assertNotIn("Default-0", st.paused)

    def test_Pauses_made_by_hand_are_left_alone(self):
        st = governor.GovState()
        ws = [w(0, paused=True)]
        acts = governor.decide(999, {"cpu": 5, "gpu": 0, "vram": 0}, ws, 1, st, LIM)
        self.assertNotIn(("resume", "Default-0"), acts)


class TestAudit(unittest.TestCase):
    TAGS = {1: "anime", 4: "cartoon"}
    CT = {"anime": "anime", "cartoon": "cartoon"}

    def test_Classes(self):
        c = lambda it: classify(it, self.TAGS, {}, self.CT)[0]
        self.assertEqual(c({"title": "Bleach", "genres": ["Animation", "Action"],
                            "originalLanguage": {"name": "Japanese"}}), "anime")
        self.assertEqual(c({"title": "The Legend of Vox Machina", "genres": ["Animation"],
                            "originalLanguage": {"name": "English"}}), "cartoon")
        self.assertEqual(c({"title": "ONE PIECE (2023)", "genres": ["Action", "Drama"],
                            "originalLanguage": {"name": "English"}}), "live")

    def test_Tag_and_override_win(self):
        it = {"title": "Devil May Cry", "year": 2025, "genres": ["Animation"],
              "originalLanguage": {"name": "English"}, "tags": [1]}
        self.assertEqual(classify(it, self.TAGS, {}, self.CT), ("anime", "tagged anime"))
        self.assertEqual(classify(it, self.TAGS, {"Devil May Cry (2025)": "cartoon"}, self.CT)[0], "cartoon")

    def test_Tags_added_by_folder_rules_do_not_count(self):
        from arbiter.audit import location_tags
        rules = [{"name": "Anime", "tags": [1], "specifications": [
            {"implementation": "RootFolderSpecification", "negate": False, "fields": [{"value": "/media/Anime-Show"}]},
            {"implementation": "SeriesTypeSpecification", "fields": [{"value": 1}]}]}]
        auto = location_tags(rules)
        vox = {"title": "The Legend of Vox Machina", "genres": ["Animation"], "tags": [1], "seriesType": "anime",
               "originalLanguage": {"name": "English"}, "path": "/media/Anime-Show/The Legend of Vox Machina"}
        self.assertEqual(classify(vox, self.TAGS, {}, self.CT, auto)[0], "cartoon")
        # the same tag added by hand on a title elsewhere still counts
        vox2 = dict(vox, path="/media/Cartoon-Show/The Legend of Vox Machina")
        self.assertEqual(classify(vox2, self.TAGS, {}, self.CT, auto)[0], "anime")

    def test_Move_drops_folder_tags_sets_type_and_refuses_existing_folder(self):
        import tempfile
        from arbiter.audit import Auditor

        class FakeArr:
            def __init__(self):
                self.calls = []

            def put(self, path, body):
                self.calls.append((path, body))

        class NoState:
            def event(self, *a):
                pass

        tmp = tempfile.mkdtemp()
        aud = Auditor({"audit": {"local_roots": {"/media/Cartoon-Show": tmp}}}, NoState(), {})
        auto = [(1, "/media/Anime-Show/")]
        vox = {"id": 9, "title": "The Legend of Vox Machina", "tags": [1, 5],
               "path": "/media/Anime-Show/The Legend of Vox Machina"}
        arr = FakeArr()
        aud.move("sonarr", arr, vox, "cartoon", "/media/Cartoon-Show", auto, {"cartoon": "cartoon"}, {"cartoon": 4})
        self.assertEqual(arr.calls[0][1], {"seriesIds": [9], "rootFolderPath": "/media/Cartoon-Show", "moveFiles": True})
        self.assertIn(("/series/editor", {"seriesIds": [9], "tags": [1], "applyTags": "remove"}), arr.calls)
        self.assertIn(("/series/editor", {"seriesIds": [9], "seriesType": "standard"}), arr.calls)
        self.assertIn(("/series/editor", {"seriesIds": [9], "tags": [4], "applyTags": "add"}), arr.calls)
        os.mkdir(os.path.join(tmp, "The Legend of Vox Machina"))
        arr2 = FakeArr()
        with self.assertRaises(RuntimeError):
            aud.move("sonarr", arr2, vox, "cartoon", "/media/Cartoon-Show", auto, {}, {})
        self.assertEqual(arr2.calls, [])

    def test_Ignore_override(self):
        self.assertEqual(classify({"title": "Warriors of the Wind"}, {}, {"Warriors of the Wind": "ignore"}, {})[0],
                         "ignore")

    def test_Roots_and_runtimes(self):
        roots = {"anime": "/media/Anime-Show", "cartoon": "/media/Cartoon-Show", "live": "/media/Show"}
        self.assertEqual(root_of("/media/Show/Lost", roots), "live")
        self.assertEqual(root_of("/media/Anime-Show/Bleach", roots), "anime")
        self.assertIsNone(root_of("/media/Movie/Up (2009)", roots))
        self.assertAlmostEqual(runtime_minutes("41:25"), 41.4167, 3)
        self.assertAlmostEqual(runtime_minutes("1:02:03"), 62.05, 2)
        self.assertIsNone(runtime_minutes(""))


class TestRedownload(unittest.TestCase):
    def test_Paths_map_to_the_app_and_its_owner(self):
        from arbiter.redownload import Redownloader, to_app_path
        lr = {"/media/Show": "/library/show", "/media/Movie": "/library/movie"}
        self.assertEqual(to_app_path("/library/show/Lost/S01/a.mkv", lr), "/media/Show/Lost/S01/a.mkv")
        self.assertIsNone(to_app_path("/library/showtime/a.mkv", lr))
        prof = {"audit": {"local_roots": lr, "roots": {"sonarr": {"live": "/media/Show"},
                                                        "radarr": {"live": "/media/Movie"}}}}
        r = Redownloader(prof, None, {"sonarr": 1, "radarr": 2})
        self.assertEqual(r.owner("/media/Movie/Up (2009)/Up.mkv"), "radarr")
        self.assertFalse(r.enabled())



class TestNeverLoseAPlayableFile(unittest.TestCase):
    def test_The_file_is_copied_before_the_app_deletes_it(self):
        import tempfile
        from arbiter.redownload import Redownloader
        d = tempfile.mkdtemp()
        path = os.path.join(d, "show", "Lost", "a.mkv")
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as h:
            h.write("episode")
        deleted = []

        class Sonarr:
            def get(self, p):
                if p == "/series":
                    return [{"id": 1, "title": "Lost", "path": "/media/Show/Lost"}]
                if p.startswith("/episodefile"):
                    return [{"id": 5, "path": "/media/Show/Lost/a.mkv"}]
                return []

            def delete(self, p):
                deleted.append(p)

        class S:
            def event(self, *a):
                pass
        prof = {"audit": {"local_roots": {"/media/Show": os.path.join(d, "show")},
                          "roots": {"sonarr": {"live": "/media/Show"}}},
                "redownload": {"keep_root": os.path.join(d, "keep")}}
        r = Redownloader(prof, S(), {"sonarr": Sonarr()})
        with self.assertRaises(RuntimeError):
            r.replace(path)
        self.assertEqual(deleted, [])
        os.makedirs(os.path.join(d, "keep"))
        r.replace(path)
        self.assertEqual(deleted, ["/episodefile/5"])
        kept = [os.path.join(a, f) for a, _, fs in os.walk(os.path.join(d, "keep")) for f in fs]
        self.assertEqual([os.path.basename(k) for k in kept], ["a.mkv"])

    def test_A_mark_from_before_the_file_was_replaced_is_stale(self):
        from arbiter.scanner import repaired_this
        day = 86400
        now = 100 * day
        self.assertTrue(repaired_this(mtime=now - 3600, queued_at=now - 7200, now=now))     # repair rewrote it
        self.assertFalse(repaired_this(mtime=now - 2 * day, queued_at=now - 11 * day, now=now))  # replaced since
        self.assertFalse(repaired_this(mtime=now - 40 * day, queued_at=now - 34 * day, now=now))  # long ago


class TranscodeTests(unittest.TestCase):
    def test_H264_goes_to_its_own_library_within_limits(self):
        import tempfile
        from arbiter.scanner import Scanner, video_codec
        from arbiter.state import State
        from arbiter import profile as profmod
        d = tempfile.mkdtemp()
        st = State(d)
        files = {}
        for name, codec, status in (("a.mkv", "h264", "clean"), ("b.mkv", "hevc", "clean"),
                                    ("c.mkv", "h264", "damaged"), ("d.mkv", "h264", "clean")):
            root = "anime-show" if name != "d.mkv" else "movie"
            path = os.path.join(d, root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
            st.record_file(path, 1, 1, status, "")
            st.set_codec(path, codec)
            files[name] = path

        class FakeUnmanic:
            queued = []
            def pending_count(self, lib):
                return 0
            def queue(self, path, lib):
                self.queued.append((os.path.basename(path), lib))

        prof = profmod._merge(profmod.copy.deepcopy(profmod.DEFAULTS), {"transcode": {
            "enabled": True, "max_pending": 1, "libraries": {os.path.join(d, "anime-show"): 1,
                                                             os.path.join(d, "movie"): 6}}})
        u = FakeUnmanic()
        sc = Scanner(prof, st, u, lambda: True)
        sc.feed_transcode()
        self.assertEqual(len(u.queued), 1)          # max_pending respected
        sc.t["max_pending"] = 10
        sc.feed_transcode()
        self.assertEqual(sorted(u.queued), [("a.mkv", 1), ("d.mkv", 6)])  # never hevc, never damaged, no repeats
        self.assertEqual(video_codec([{"codec_type": "video", "codec_name": "mjpeg",
                                       "disposition": {"attached_pic": 1}},
                                      {"codec_type": "video", "codec_name": "h264"}]), "h264")

    def test_Records_of_gone_files_do_not_block_the_queue(self):
        import tempfile
        from arbiter.scanner import Scanner
        from arbiter.state import State
        from arbiter import profile as profmod
        d = tempfile.mkdtemp()
        st = State(d)
        root = os.path.join(d, "movie")
        os.makedirs(root)
        for i in range(20):                              # gone, and biggest, so they come first
            gone = os.path.join(root, "gone%d.mkv" % i)
            st.record_file(gone, 100, 1, "clean", "")
            st.set_codec(gone, "h264")
        here = os.path.join(root, "here.mkv")
        open(here, "w").close()
        st.record_file(here, 1, 1, "clean", "")
        st.set_codec(here, "h264")

        class FakeUnmanic:
            queued = []
            def pending_count(self, lib):
                return 0
            def queue(self, path, lib):
                self.queued.append(path)

        prof = profmod._merge(profmod.copy.deepcopy(profmod.DEFAULTS), {"transcode": {
            "enabled": True, "max_pending": 1, "max_per_day": 5, "libraries": {root: 6}}})
        u = FakeUnmanic()
        sc = Scanner(prof, st, u, lambda: True)
        sc.feed_transcode()
        self.assertEqual(u.queued, [here])
        sent = st.q("SELECT COUNT(*) FROM files WHERE transcode_at > ?", (time.time() - 86400,), one=True)[0]
        self.assertEqual(sent, 1)                        # gone files do not use up the daily limit
        self.assertEqual(sc.existing("SELECT path FROM files WHERE status='clean' ORDER BY size DESC", 1), [here])


class TestRepairRetry(unittest.TestCase):
    def test_Dropped_or_failed_repair_is_queued_again_then_given_up(self):
        import tempfile
        from arbiter import profile as profmod
        from arbiter.scanner import Scanner
        from arbiter.state import State
        d = tempfile.mkdtemp()
        st = State(d)
        path = os.path.join(d, "x.mkv")
        open(path, "w").close()
        s = os.stat(path)
        st.record_file(path, s.st_size, int(s.st_mtime), "damaged", "timestamps")
        st.q("UPDATE files SET checked_at=?, queued_at=? WHERE path=?", (time.time() - 9000, time.time() - 8000, path))

        class U:
            result = None
            def busy_with(self, p):
                return False
            def last_task(self, p, since):
                return self.result
        u = U()
        sc = Scanner(profmod._merge(profmod.copy.deepcopy(profmod.DEFAULTS), {}), st, u, lambda: True)
        self.assertIsNone(sc.due(path))                       # never ran: queued again
        self.assertIsNone(st.file_row(path)[5])
        for _ in range(2):                                   # fails twice more: then judged
            st.q("UPDATE files SET queued_at=? WHERE path=?", (time.time() - 8000, path))
            u.result = False
            r = sc.due(path)
        self.assertIsNotNone(r)
        st.q("UPDATE files SET queued_at=?, repair_tries=0 WHERE path=?", (time.time() - 8000, path))
        u.result = True                                       # ran fine: look at the file again
        self.assertIsNotNone(sc.due(path))


class TestStateAndClient(unittest.TestCase):
    def test_Governor_pauses_survive_a_restart(self):
        import tempfile
        from arbiter.state import State
        d = tempfile.mkdtemp()
        State(d).set_gov_paused({"Default-1", "Default-3"})
        self.assertEqual(State(d).gov_paused(), {"Default-1", "Default-3"})
        State(d).set_gov_paused(set())
        self.assertEqual(State(d).gov_paused(), set())

    def test_Terminate_uses_DELETE(self):
        from arbiter import clients
        seen = []
        orig = clients._call
        clients._call = lambda method, url, body=None, **k: seen.append((method, url, body)) or {}
        try:
            clients.Unmanic("http://u:8888").terminate("Default-2")
        finally:
            clients._call = orig
        self.assertEqual(seen, [("DELETE", "http://u:8888/unmanic/api/v2/workers/worker/terminate",
                                 {"worker_id": "Default-2"})])


class FakeArr:
    def __init__(self, items, profiles):
        self.items = {i["id"]: i for i in items}
        self.profiles = profiles
        self.puts = []

    def get(self, path):
        if path == "/tag":
            return [{"id": 1, "label": "anime"}, {"id": 4, "label": "cartoon"}]
        if path == "/qualityprofile":
            return self.profiles
        if path == "/autotagging":
            return []
        if path.startswith("/movie/"):
            return self.items[int(path.rsplit("/", 1)[1])]
        if path == "/movie":
            return list(self.items.values())
        raise AssertionError(path)

    def put(self, path, body):
        self.puts.append((path, body))


class TestHookPlacement(unittest.TestCase):
    def setUp(self):
        import tempfile
        from arbiter.state import State
        self.state = State(tempfile.mkdtemp())

    def auditor(self, arr):
        from arbiter.audit import Auditor
        prof = {"audit": {"action": "fix", "max_moves_per_run": 0,
                          "roots": {"radarr": {"anime": "/media/Anime-Movie", "cartoon": "/media/Cartoon-Movie",
                                               "live": "/media/Movie"}, "sonarr": {}},
                          "tags": {"radarr": {"cartoon": "cartoon"}}, "overrides": {},
                          "profiles": {"radarr": {"anime": "Anime"}}}}
        return Auditor(prof, self.state, {"radarr": arr})

    def test_Hook_moves_one_new_title_and_sets_its_profile(self):
        akira = {"id": 7, "title": "Akira", "year": 1988, "path": "/media/Movie/Akira (1988)",
                 "genres": ["Animation"], "originalLanguage": {"name": "Japanese"}, "tags": [], "qualityProfileId": 1}
        other = {"id": 8, "title": "Shrek", "year": 2001, "path": "/media/Movie/Shrek (2001)",
                 "genres": ["Animation"], "originalLanguage": {"name": "English"}, "tags": [], "qualityProfileId": 1}
        arr = FakeArr([akira, other], [{"id": 1, "name": "Any"}, {"id": 7, "name": "Anime"}])
        res = self.auditor(arr).place_now("radarr", 7)   # no move limit on the hook path
        self.assertEqual(res["moved"], ["Akira"])
        self.assertIn(("/movie/editor", {"movieIds": [7], "rootFolderPath": "/media/Anime-Movie", "moveFiles": True}), arr.puts)
        self.assertIn(("/movie/editor", {"movieIds": [7], "qualityProfileId": 7}), arr.puts)
        self.assertFalse(any(8 in b.get("movieIds", []) for _, b in arr.puts))   # only the hooked title

    def test_Hook_ignores_other_apps(self):
        self.assertIsNone(self.auditor(FakeArr([], [])).place_now("readarr", 1))


class TestWebHook(unittest.TestCase):
    def test_POST_hook_hands_the_event_over(self):
        import json as _j, threading as _t, urllib.request as _u
        from arbiter import web
        got, done = [], _t.Event()
        httpd = web.serve(0, lambda: {}, lambda: [], lambda app, body: (got.append((app, body)), done.set()))
        port = httpd.server_address[1]
        req = _u.Request("http://127.0.0.1:%d/hook/radarr" % port, method="POST",
                         data=_j.dumps({"eventType": "MovieAdded", "movie": {"id": 3}}).encode())
        self.assertEqual(_u.urlopen(req, timeout=5).read(), b"ok")
        done.wait(5)
        httpd.shutdown()
        httpd.server_close()
        self.assertEqual(got, [("radarr", {"eventType": "MovieAdded", "movie": {"id": 3}})])


class TestFastLane(unittest.TestCase):
    def lane(self, reqs):
        import tempfile, time as _time
        from arbiter.fastlane import FastLane
        from arbiter.state import State
        bumped = []

        class Sab:
            def bump(self, nzo):
                bumped.append(nzo)

        class Seerr:
            def get(self, path):
                return {"results": reqs}
        now = _time.strftime("%Y-%m-%dT%H:%M:%S.000Z", _time.gmtime())
        for r in reqs:
            r.setdefault("createdAt", now)
        return FastLane({"enabled": True, "window_hours": 48}, {"sabnzbd": Sab(), "seerr": Seerr()},
                        State(tempfile.mkdtemp())), bumped

    def grab(self, app, item_id, nzo="SABnzbd_nzo_abc"):
        key = "series" if app == "sonarr" else "movie"
        return {"eventType": "Grab", key: {"id": item_id, "title": "X"}, "downloadId": nzo,
                "downloadClientType": "SABnzbd"}

    def test_Requested_title_goes_to_the_top(self):
        lane, bumped = self.lane([{"type": "movie", "media": {"externalServiceId": 42}}])
        self.assertTrue(lane.on_grab("radarr", self.grab("radarr", 42)))
        self.assertEqual(bumped, ["SABnzbd_nzo_abc"])

    def test_Backlog_grab_is_left_alone(self):
        lane, bumped = self.lane([{"type": "movie", "media": {"externalServiceId": 42}},
                                  {"type": "tv", "media": {"externalServiceId": 7}}])
        self.assertFalse(lane.on_grab("radarr", self.grab("radarr", 7)))     # 7 is a show, not this movie
        self.assertFalse(lane.on_grab("sonarr", self.grab("sonarr", 8)))
        self.assertEqual(bumped, [])

    def test_Old_request_does_not_count(self):
        lane, bumped = self.lane([{"type": "tv", "media": {"externalServiceId": 7},
                                   "createdAt": "2026-01-01T00:00:00.000Z"}])
        self.assertFalse(lane.on_grab("sonarr", self.grab("sonarr", 7)))

    def test_Non_SAB_grab_is_ignored(self):
        lane, bumped = self.lane([{"type": "tv", "media": {"externalServiceId": 7}}])
        self.assertIsNone(lane.on_grab("sonarr", self.grab("sonarr", 7, nzo="ABCDEF123")))

    def test_New_requested_series_searches_its_first_episodes_now(self):
        lane, _ = self.lane([{"type": "tv", "media": {"externalServiceId": 7}}])
        posted = []

        class Sonarr:
            def get(self, path):
                ep = lambda i, s, e, has=False, mon=True, air="2020-01-01T00:00:00Z": {
                    "id": i, "seasonNumber": s, "episodeNumber": e, "hasFile": has, "monitored": mon, "airDateUtc": air}
                return [ep(1, 0, 1), ep(2, 1, 1, has=True), ep(3, 1, 2), ep(4, 1, 3, mon=False), ep(5, 1, 4),
                        ep(6, 2, 1), ep(7, 2, 2), ep(8, 2, 3, air="2999-01-01T00:00:00Z")]

            def post(self, path, body):
                posted.append((path, body))
        lane.apps["sonarr"] = Sonarr()
        self.assertEqual(lane.first_episodes(7, wait_seconds=1), [3, 5, 6])
        self.assertEqual(posted, [("/command", {"name": "EpisodeSearch", "episodeIds": [3, 5, 6]})])
        self.assertFalse(lane.first_episodes(99, wait_seconds=1))     # not requested: left to Sonarr

    def test_Request_matched_by_TVDB_id_before_Seerr_knows_the_Sonarr_id(self):
        from arbiter.fastlane import requested
        reqs = [{"type": "tv", "media": {"externalServiceId": None, "tvdbId": 85249},
                 "createdAt": "2999-01-01T00:00:00.000Z"}]
        self.assertTrue(requested(reqs, "sonarr", {"id": 160, "tvdbId": 85249}, 0))
        self.assertFalse(requested(reqs, "sonarr", {"id": 160, "tvdbId": 1}, 0))

    def test_SAB_key_from_ini(self):
        import tempfile, os as _os
        from arbiter.clients import read_key
        d = tempfile.mkdtemp()
        p = _os.path.join(d, "sabnzbd.ini")
        open(p, "w").write("[misc]\nnzb_key = nope\napi_key = abc123\n")
        self.assertEqual(read_key(p), "abc123")



class SabCleanTest(unittest.TestCase):
    def test_Only_old_failed_downloads_are_removed(self):
        import tempfile
        from arbiter.sabclean import SabClean
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "anime-shows", "Bad.Release"))
        os.makedirs(os.path.join(root, "anime-shows", "Good.Release"))
        os.makedirs(os.path.join(root, "anime-shows", "Bad.But.New"))
        old = time.time() - 3 * 86400
        for n in ("Bad.Release", "Good.Release"):
            os.utime(os.path.join(root, "anime-shows", n), (old, old))

        class Sab:
            def api(self, **kw):
                return {"history": {"slots": [{"name": "Bad.Release"}, {"name": "Bad.But.New"}]}}

        class St:
            def event(self, *a):
                pass
        removed = SabClean({"enabled": True, "roots": [root]}, Sab(), {}, St()).run_once()
        self.assertEqual([os.path.basename(p) for p in removed], ["Bad.Release"])
        self.assertTrue(os.path.isdir(os.path.join(root, "anime-shows", "Good.Release")))


if __name__ == "__main__":
    unittest.main()
