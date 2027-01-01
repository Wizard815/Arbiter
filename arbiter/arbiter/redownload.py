"""Replace files Media Doctor could not save.

When a file is still damaged after its repair, Arbiter asks the app that
owns it (Sonarr or Radarr) to delete it and search for a new copy. The app
does the delete itself, so its history applies, and the new download lands
through the normal import. A damaged file often still plays, and the app may
have no recycle bin, so the file is copied to `keep_root` first; without that
copy nothing is deleted. `max_per_day` caps how many files this can remove in
a day."""
import logging
import os
import shutil
import time


class Untracked(RuntimeError):
    """The app does not know this file: a stray copy, not something it can replace."""

log = logging.getLogger("arbiter.redownload")


def to_app_path(path, local_roots):
    """/library/show/Lost/... -> /media/Show/Lost/... (the app's view)."""
    for app_root, local in local_roots.items():
        local = local.rstrip("/")
        if path == local or path.startswith(local + "/"):
            return app_root.rstrip("/") + path[len(local):]
    return None


class Redownloader:
    def __init__(self, prof, state, apps):
        self.cfg = prof.get("redownload", {})
        self.local_roots = prof["audit"].get("local_roots", {})
        self.roots = prof["audit"].get("roots", {})
        self.state = state
        self.apps = apps

    def enabled(self):
        return bool(self.cfg.get("enabled", False))

    def budget(self):
        day = time.time() - 86400
        done = self.state.q("SELECT COUNT(*) FROM events WHERE kind='redownload' AND ts > ?", (day,), one=True)[0]
        return max(0, int(self.cfg.get("max_per_day", 10)) - done)

    def owner(self, app_path):
        for app, roots in self.roots.items():
            for r in roots.values():
                if app_path.startswith(r.rstrip("/") + "/") and app in self.apps:
                    return app
        return None

    def keep(self, path):
        """Copy the file aside before the app deletes it."""
        root = self.cfg.get("keep_root", "/second-recycle")
        if not os.path.isdir(root):
            raise RuntimeError("%s is not mounted, so there is nowhere to keep the old file" % root)
        folder = os.path.join(root, time.strftime("%Y-%m-%d"), "redownload-%d" % (time.time() * 1000))
        os.makedirs(folder)
        dest = os.path.join(folder, os.path.basename(path))
        shutil.copy2(path, dest)
        if os.path.getsize(dest) != os.path.getsize(path):
            raise RuntimeError("the copy of %s is incomplete" % path)
        return dest

    def replace(self, path):
        """Delete one file through its app and search again. Returns a note."""
        app_path = to_app_path(path, self.local_roots)
        app = app_path and self.owner(app_path)
        if not app:
            raise Untracked("no Sonarr/Radarr root holds this file")
        arr = self.apps[app]
        if app == "sonarr":
            series = [s for s in arr.get("/series") if app_path.startswith(s["path"].rstrip("/") + "/")]
            if not series:
                raise Untracked("Sonarr does not track this folder")
            sid = series[0]["id"]
            files = [f for f in arr.get("/episodefile?seriesId=%d" % sid) if f.get("path") == app_path]
            if not files:
                raise Untracked("Sonarr does not know this file")
            fid = files[0]["id"]
            self.keep(path)
            eps = [e["id"] for e in arr.get("/episode?seriesId=%d" % sid) if e.get("episodeFileId") == fid]
            arr.delete("/episodefile/%d" % fid)
            if eps:
                arr.post("/command", {"name": "EpisodeSearch", "episodeIds": eps})
            note = "%s: deleted, searching %d episode(s)" % (series[0]["title"], len(eps))
        else:
            movies = [m for m in arr.get("/movie") if m.get("movieFile", {}).get("path") == app_path]
            if not movies:
                raise Untracked("Radarr does not know this file")
            m = movies[0]
            self.keep(path)
            arr.delete("/moviefile/%d" % m["movieFile"]["id"])
            arr.post("/command", {"name": "MoviesSearch", "movieIds": [m["id"]]})
            note = "%s: deleted, searching" % m["title"]
        self.state.event("redownload", "%s (%s)" % (path, note))
        log.info("redownload: %s -> %s", path, note)
        return note
