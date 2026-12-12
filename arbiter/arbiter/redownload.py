"""Replace files Media Doctor could not save.

When a file is still damaged after its repair, Arbiter asks the app that
owns it (Sonarr or Radarr) to delete it and search for a new copy. The app
does the delete itself, so its recycle bin and history apply, and the new
download lands through the normal import. `max_per_day` caps how many files
this can remove in a day."""
import logging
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
            arr.delete("/moviefile/%d" % m["movieFile"]["id"])
            arr.post("/command", {"name": "MoviesSearch", "movieIds": [m["id"]]})
            note = "%s: deleted, searching" % m["title"]
        self.state.event("redownload", "%s (%s)" % (path, note))
        log.info("redownload: %s -> %s", path, note)
        return note
