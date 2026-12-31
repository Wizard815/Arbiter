"""python -m arbiter --profile /config/profile.toml"""
import argparse
import logging
import os
import signal
import sys
import threading
import time

from . import VERSION, governor, metrics, profile, state as state_mod, web
from .audit import Auditor
from .dualaudio import DualAudio
from .clients import Arr, Sabnzbd, Seerr, Unmanic, read_key
from .fastlane import FastLane
from .sabclean import SabClean
from .redownload import Redownloader
from .scanner import Scanner

log = logging.getLogger("arbiter")


class Arbiter:
    def __init__(self, prof):
        self.p = prof
        self.lim = prof["limits"]
        self.state = state_mod.State(prof["data_dir"])
        self.unmanic = Unmanic(prof["unmanic"]["url"])
        self.cpu = metrics.CpuMeter()
        # remember across restarts which workers we paused, or a restart
        # would leave them paused with nobody to resume them
        self.gov = governor.GovState(paused=self.state.gov_paused())
        self.m = {"cpu": None, "gpu": None, "vram": None}
        self.gpu_info = None
        self.workers, self.slots, self.unmanic_error = [], 0, None
        self.stop = threading.Event()
        self.apps = {}
        for name, conf in prof["apps"].items():
            try:
                key = read_key(conf["key_file"])
                cls = {"seerr": Seerr, "sabnzbd": Sabnzbd}.get(name)
                self.apps[name] = cls(conf["url"], key) if cls else Arr(name, conf["url"], key)
            except Exception as e:
                log.warning("app %s not usable: %s", name, e)
        self.redownloader = Redownloader(prof, self.state, self.apps)
        self.scanner = Scanner(prof, self.state, self.unmanic, self.scan_gate, self.redownloader)
        self.auditor = Auditor(prof, self.state, self.apps)
        self.fastlane = FastLane(prof["fastlane"], self.apps, self.state)
        self.dualaudio = DualAudio(prof, self.state, self.apps)
        self.sabclean = SabClean(prof["sabclean"], self.apps.get("sabnzbd"), self.apps, self.state)

    def scan_gate(self):
        return not self.stop.is_set() and governor.scanning_allowed(self.m, self.lim)

    # governor ---------------------------------------------------------------
    def library_for(self, path):
        """Which Unmanic library a terminated task came from (for re-queueing)."""
        row = self.state.file_row(path)
        if row and ((row[5] or 0) > time.time() - 86400 or (row[4] or 0) > time.time() - 86400):
            return self.p["unmanic"]["repair_library_id"]
        best = None
        for lib in self.unmanic.libraries():
            if lib["id"] == self.p["unmanic"]["repair_library_id"]:
                continue
            root = lib["path"].rstrip("/") + "/"
            if path.startswith(root) and (best is None or len(root) > len(best["path"])):
                best = lib
        return best["id"] if best else None

    def govern_once(self):
        self.m["cpu"] = self.cpu.percent()
        self.gpu_info = metrics.gpu(self.lim["gpu_index"])
        self.m["gpu"] = self.gpu_info["util"] if self.gpu_info else None
        self.m["vram"] = self.gpu_info["vram_percent"] if self.gpu_info else None
        try:
            self.workers = self.unmanic.workers()
            self.slots = int(self.unmanic.worker_group(self.p["unmanic"]["worker_group_id"])["number_of_workers"])
            self.unmanic_error = None
        except Exception as e:
            self.unmanic_error = str(e)
            return
        paused_before = set(self.gov.paused)
        for act, arg in governor.decide(time.time(), self.m, self.workers, self.slots, self.gov, self.lim):
            try:
                if act == "slots":
                    self.unmanic.set_worker_count(self.p["unmanic"]["worker_group_id"], arg)
                    self.state.event("governor", "worker slots %d -> %d (%s)" % (self.slots, arg, self.gov.note))
                    self.slots = arg
                elif act == "pause":
                    self.unmanic.pause(arg)
                    self.state.event("governor", "paused %s (%s)" % (arg, self.gov.note))
                elif act == "resume":
                    self.unmanic.resume(arg)
                    self.state.event("governor", "resumed %s" % arg)
                elif act == "terminate":
                    w = next((x for x in self.workers if x["id"] == arg), {})
                    f = w.get("current_file")
                    if f:
                        lib = self.library_for(f)
                        if lib:
                            self.state.add_requeue(f, lib)
                    self.unmanic.terminate(arg)
                    self.state.event("governor", "terminated %s to free VRAM (%s), will queue it again" % (arg, f))
                log.info("governor: %s %s (%s)", act, arg, self.gov.note)
            except Exception as e:
                log.warning("governor action %s %s failed: %s", act, arg, e)
        if self.gov.paused != paused_before:
            self.state.set_gov_paused(self.gov.paused)
        # put back what was terminated, once there is room again
        if self.scan_gate():
            for path, lib in self.state.take_requeue():
                try:
                    if os.path.exists(path):
                        self.unmanic.queue(path, lib)
                        self.state.event("governor", "queued again: %s" % path)
                except Exception as e:
                    if "already exists" not in str(e):
                        log.warning("re-queue %s failed: %s", path, e)
                        continue
                self.state.drop_requeue(path)

    def govern_loop(self):
        while not self.stop.is_set():
            try:
                self.govern_once()
            except Exception as e:
                log.exception("governor error: %s", e)
            self.stop.wait(self.lim["interval_seconds"])

    def audit_loop(self):
        self.stop.wait(60)
        while not self.stop.is_set():
            self.auditor.run_once()
            self.stop.wait(float(self.p["audit"]["interval_hours"]) * 3600)

    def dualaudio_loop(self):
        self.stop.wait(120)
        while not self.stop.is_set():
            try:
                self.dualaudio.run_once()
            except Exception as e:
                log.warning("dual-audio run failed: %s", e)
            self.stop.wait(float(self.p["dualaudio"]["interval_minutes"]) * 60)

    def sabclean_loop(self):
        self.stop.wait(300)
        while not self.stop.is_set():
            try:
                self.sabclean.run_once()
            except Exception as e:
                log.warning("SAB clean-up failed: %s", e)
            self.stop.wait(float(self.p["sabclean"].get("interval_hours", 24)) * 3600)

    def _first_episodes(self, series):
        try:
            self.fastlane.first_episodes(series)
        except Exception as e:
            log.warning("fast lane first episodes %s failed: %s", series.get("id"), e)

    def on_hook(self, app, body):
        """Sonarr SeriesAdd / Radarr MovieAdded: place the new title now."""
        ev = body.get("eventType")
        item = body.get("series") if app == "sonarr" else body.get("movie")
        if ev == "Test":
            self.state.event("hook", "%s webhook test received" % app)
            return
        if ev == "Grab":
            try:
                self.fastlane.on_grab(app, body)
            except Exception as e:
                log.warning("fast lane %s failed: %s", app, e)
            return
        if ev == "SeriesAdd" and item and item.get("id") is not None:
            # in its own thread: it waits for Sonarr to load the episodes
            threading.Thread(target=self._first_episodes, args=(item,), daemon=True, name="fastlane").start()
        if not (self.p["audit"]["enabled"] and self.p["audit"].get("hook", True)):
            return
        if ev not in ("SeriesAdd", "MovieAdded") or not item or item.get("id") is None:
            return
        try:
            res = self.auditor.place_now(app, item["id"])
            if res and res["moved"]:
                self.state.event("hook", "%s added %s: moved %s" % (app, item.get("title"), ", ".join(res["moved"])))
        except Exception as e:
            log.warning("hook %s %s failed: %s", app, item.get("id"), e)

    # status -----------------------------------------------------------------
    def snapshot(self):
        names = {w["id"]: w.get("name", w["id"]) for w in self.workers}
        return {
            "version": VERSION, "profile": self.p["name"], "time": time.time(),
            "limits": {k: self.lim[k] for k in ("max_workers", "cpu_percent", "gpu_percent", "vram_percent")},
            "metrics": dict(self.m), "gpu": self.gpu_info,
            "governor": {"note": self.gov.note or "starting", "paused_by_arbiter": sorted(self.gov.paused)},
            "unmanic": {"slots": self.slots, "error": self.unmanic_error, "workers": [
                {"id": w["id"], "name": names[w["id"]], "idle": w.get("idle"), "paused": w.get("paused"),
                 "by_arbiter": w["id"] in self.gov.paused,
                 "file": os.path.basename(w.get("current_file") or "")} for w in self.workers]},
            "scan": {"enabled": self.p["scan"]["enabled"], "counts": self.state.counts(),
                     "progress": {k: v for k, v in self.scanner.progress.items() if k != "current"},
                     "current": [os.path.basename(x) for x in self.scanner.progress["current"]]},
            "audit": {"last_run": self.auditor.last_run, "summary": self.auditor.last_summary,
                      "action": self.p["audit"]["action"]},
            "dualaudio": {"enabled": self.dualaudio.enabled(), "mode": self.dualaudio.mode,
                          "counts": self.dualaudio.summary},
            "findings": self.state.open_findings(1000),
            "events": self.state.recent_events(40),
        }

    def run(self):
        hook = self.on_hook if (self.p["audit"]["enabled"] and self.p["audit"].get("hook", True)) \
            or self.fastlane.enabled() else None
        web.serve(self.p["web"]["port"], self.snapshot, self.state.open_findings, hook)
        threads = [threading.Thread(target=self.govern_loop, name="governor", daemon=True)]
        if self.p["scan"]["enabled"]:
            threads.append(threading.Thread(target=self.scanner.run, name="scanner", daemon=True))
        if self.p["audit"]["enabled"]:
            threads.append(threading.Thread(target=self.audit_loop, name="audit", daemon=True))
        if self.dualaudio.enabled():
            threads.append(threading.Thread(target=self.dualaudio_loop, name="dualaudio", daemon=True))
        if self.sabclean.enabled():
            threads.append(threading.Thread(target=self.sabclean_loop, name="sabclean", daemon=True))
        for t in threads:
            t.start()
        self.state.event("start", "Arbiter %s started with profile %s" % (VERSION, self.p["name"]))
        log.info("Arbiter %s running, profile %s, status on :%s", VERSION, self.p["name"], self.p["web"]["port"])
        self.stop.wait()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="arbiter")
    ap.add_argument("--profile", default=os.environ.get("ARBITER_PROFILE", "/config/profile.toml"))
    ap.add_argument("--audit-once", action="store_true", help="run one audit, print it and exit")
    ap.add_argument("--audio-report", action="store_true",
                    help="list anime missing Japanese or English audio and exit (grabs nothing)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stdout)
    prof = profile.load(args.profile)
    a = Arbiter(prof)
    if args.audio_report:
        print(a.dualaudio.report(a.dualaudio.scan()))
        for f in a.state.open_findings(2000):
            if f["source"] == "dualaudio":
                print("%s | %s" % (f["title"], f["detail"]))
        return 0
    if args.audit_once:
        print(a.auditor.run_once())
        for f in a.state.open_findings():
            print("%-8s %-7s %s | %s" % (f["severity"], f["source"], f["title"], f["detail"]))
        return 0

    def bye(signum, _):
        a.scanner.stop = True
        a.stop.set()
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    a.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
