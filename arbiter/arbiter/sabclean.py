"""Daily clean-up of SABnzbd's completed folder.

A download that SABnzbd marks failed (the dual-audio guard rejects it, a
repair fails) keeps its files in the completed folder; Sonarr/Radarr drop it
from SAB's history and grab another release, so nothing ever deletes it.
Once a day this removes a folder there when SAB's history (or, failing that,
Sonarr/Radarr's) says that release failed and it is older than `min_age_hours`.
Folders nobody knows about are left alone."""
import logging
import os
import shutil
import time

log = logging.getLogger("arbiter.sabclean")


class SabClean:
    def __init__(self, conf, sab, apps, state):
        self.conf = conf or {}
        self.sab = sab
        self.apps = apps
        self.state = state

    def enabled(self):
        return bool(self.conf.get("enabled")) and self.sab is not None and bool(self.conf.get("roots"))

    def failed_names(self):
        names = set()
        try:
            h = self.sab.api(mode="history", limit=1000, failed_only=1)["history"]["slots"]
            names |= {s.get("name") for s in h}
        except Exception as e:
            log.warning("SAB history unreachable: %s", e)
        for kind in ("sonarr", "radarr"):
            arr = self.apps.get(kind)
            if not arr:
                continue
            try:
                ok, bad = set(), set()
                for r in arr.get("/history?pageSize=3000&sortKey=date&sortDirection=descending")["records"]:
                    ev = r.get("eventType")
                    if ev == "downloadFailed":
                        bad.add(r.get("sourceTitle"))
                    elif ev in ("downloadFolderImported", "downloadImported"):
                        ok.add(r.get("sourceTitle"))
                names |= bad - ok
            except Exception as e:
                log.warning("%s history unreachable: %s", kind, e)
        names.discard(None)
        return names

    def run_once(self, now=None):
        if not self.enabled():
            return []
        now = now or time.time()
        min_age = float(self.conf.get("min_age_hours", 24)) * 3600
        failed = self.failed_names()
        removed = []
        for root in self.conf["roots"]:
            if not os.path.isdir(root):
                continue
            for cat in sorted(os.listdir(root)):
                d = os.path.join(root, cat)
                if not os.path.isdir(d):
                    continue
                for name in sorted(os.listdir(d)):
                    p = os.path.join(d, name)
                    try:
                        old = now - os.path.getmtime(p) > min_age
                    except OSError:
                        continue
                    if name in failed and old:
                        shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
                        removed.append(p)
        if removed:
            self.state.event("sabclean", "removed %d failed downloads from SAB's folder" % len(removed))
            log.info("removed %d failed downloads: %s", len(removed), ", ".join(os.path.basename(x) for x in removed[:5]))
        return removed
