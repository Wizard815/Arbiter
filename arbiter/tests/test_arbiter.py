"""python3 -m unittest discover -s tests -v   (from the arbiter/ folder)"""
import os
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


if __name__ == "__main__":
    unittest.main()
