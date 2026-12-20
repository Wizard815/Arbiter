"""Library audit: is everything where it belongs, complete and healthy?

  placement   each Sonarr series / Radarr movie is classed as anime, cartoon
              or live action and must sit in that class's root folder
              (a movie never under a show root, a western cartoon never in
              anime). The class comes from, in order: a per-title override in
              the profile, the item's own class tag (`anime`, `cartoon`), then
              genres plus original language (Japanese animation is anime).
  runtime     files much shorter than the runtime Sonarr/Radarr expect
              (incomplete downloads that still play cleanly)
  seerr       requests approved but never sent, failed requests, no default
              server for movies or shows
  health      what each app's own health check reports

With `action = "fix"` misplaced titles are moved with the app's own editor
(files are moved by Sonarr/Radarr), at most `max_moves_per_run` per run.
"""
import logging
import re
import threading
import time

log = logging.getLogger("arbiter.audit")

CLASSES = ("anime", "cartoon", "live")


def runtime_minutes(text):
    """'41:25' -> 41.4, '1:02:03' -> 62.05, '' -> None."""
    if not text:
        return None
    parts = [float(p) for p in re.findall(r"[\d.]+", str(text))]
    if len(parts) == 3:
        return parts[0] * 60 + parts[1] + parts[2] / 60
    if len(parts) == 2:
        return parts[0] + parts[1] / 60
    return None


def location_tags(rules):
    """[(tag_id, root)] that an app's auto-tagging adds because of the root folder.

    Such a tag says where a title is, not what it is, so it must not decide the
    class (Sonarr tagging everything in Anime-Show `anime` would hide every
    cartoon filed there)."""
    out = []
    for rule in rules or []:
        roots = [f.get("value") for s in rule.get("specifications", [])
                 if s.get("implementation") == "RootFolderSpecification" and not s.get("negate")
                 for f in s.get("fields", []) if f.get("value")]
        for tag in rule.get("tags", []):
            out += [(tag, r.rstrip("/") + "/") for r in roots]
    return out


def classify(item, tag_names, overrides, class_tags, auto=()):
    """('anime'|'cartoon'|'live', why). `auto` is location_tags() of the app."""
    title = item.get("title") or ""
    for key in (title, "%s (%s)" % (title, item.get("year"))):
        if key in overrides:
            return overrides[key], "override in profile"
    path = item.get("path") or ""
    own = [t for t in item.get("tags", []) if not any(t == at and path.startswith(r) for at, r in auto)]
    names = {tag_names.get(t, "").lower() for t in own}
    hits = [c for c, label in class_tags.items() if label and label.lower() in names]
    if len(hits) == 1:
        return hits[0], "tagged %s" % class_tags[hits[0]]
    genres = set(item.get("genres") or [])
    lang = (item.get("originalLanguage") or {}).get("name")
    animated = bool(genres & {"Animation", "Anime"})
    # Sonarr's series type is set when a title is added (often from the folder
    # chosen), so it only decides when the original language is unknown
    if animated and (lang == "Japanese" or "Anime" in genres or
                     (not lang and item.get("seriesType") == "anime")):
        return "anime", "Japanese animation"
    if animated:
        return "cartoon", "animation, original language %s" % (lang or "unknown")
    return "live", "not animated"


def root_of(path, roots):
    """Which configured class root a path is under (longest match), or None."""
    hits = [(len(root.rstrip("/")), cls) for cls, root in roots.items()
            if path.startswith(root.rstrip("/") + "/")]
    return max(hits)[1] if hits else None


class Auditor:
    def __init__(self, prof, state, apps):
        self.a = prof["audit"]
        self.state = state
        self.apps = apps          # {'sonarr': Arr, 'radarr': Arr, 'readarr': Arr, 'seerr': Seerr}
        self.last_run = None
        self.last_summary = {}
        self.lock = threading.Lock()     # one audit or hook check at a time

    def _f(self, seen, key, source, kind, severity, title, detail, data=None):
        seen.add(key)
        self.state.upsert_finding(key, source, kind, severity, title, detail, data)

    # placement + runtime -----------------------------------------------
    def placement(self, app, seen, moves, only_id=None):
        """Check placement of every title, or of one (only_id) for a webhook."""
        arr = self.apps.get(app)
        roots = self.a["roots"].get(app) or {}
        if not arr or not roots:
            return 0
        tags = {t["id"]: t["label"] for t in arr.get("/tag")}
        label_to_id = {v.lower(): k for k, v in tags.items()}
        class_tags = self.a["tags"].get(app) or {}
        res = "/series" if app == "sonarr" else "/movie"
        items = [arr.get("%s/%d" % (res, only_id))] if only_id is not None else arr.get(res)
        other_roots = self.a["roots"].get("radarr" if app == "sonarr" else "sonarr") or {}
        try:
            auto = location_tags(arr.get("/autotagging"))
        except Exception:
            auto = []
        n = 0
        for it in items:
            cls, why = classify(it, tags, self.a["overrides"], class_tags, auto)
            if cls == "ignore":
                continue
            path = it.get("path") or ""
            where = root_of(path, roots)
            key = "place:%s:%s" % (app, it["id"])
            kind_word = "series" if app == "sonarr" else "movie"
            if root_of(path, other_roots) and not where:
                self._f(seen, key, "audit", "wrong_type", "error", it["title"],
                        "this %s is in a %s folder (%s)" % (kind_word, "movie" if app == "sonarr" else "show", path),
                        {"app": app, "id": it["id"], "path": path, "class": cls})
                n += 1
                continue
            want = roots.get(cls)
            if want and where != cls:
                detail = "is in %s but looks %s (%s); belongs in %s" % (
                    path.rsplit("/", 1)[0], {"live": "live action"}.get(cls, cls), why, want)
                data = {"app": app, "id": it["id"], "path": path, "class": cls, "want": want}
                if self.a["action"] == "fix" and (only_id is not None or len(moves) < self.a["max_moves_per_run"]):
                    try:
                        self.move(app, arr, it, cls, want, auto, class_tags, label_to_id)
                        moves.append(it["title"])
                        self.state.event("move", "%s: moved %s to %s" % (app, it["title"], want))
                        detail = "moving to %s (%s)" % (want, why)
                    except Exception as e:
                        detail += "; not moved: %s" % e
                self._f(seen, key, "audit", "misplaced", "warning", it["title"], detail, data)
                n += 1
        return n

    def move(self, app, arr, it, cls, want, auto, class_tags, label_to_id):
        """Have Sonarr/Radarr move a title (and its files) to the `want` root.

        Safe by construction:
          - never into a folder that already exists (two releases would merge)
          - tags that the app's auto-tagging added for the OLD folder are
            removed, or the next audit would read them as hand-made and move
            the title back
          - Sonarr's series type follows the class (anime numbering only for
            anime)
        """
        path = it.get("path") or ""
        name = path.rstrip("/").rsplit("/", 1)[-1]
        local = (self.a.get("local_roots") or {}).get(want)
        if local:
            import os
            if os.path.exists(os.path.join(local, name)):
                raise RuntimeError("%s/%s already exists" % (want, name))
        ids = "seriesIds" if app == "sonarr" else "movieIds"
        editor = "/series/editor" if app == "sonarr" else "/movie/editor"
        arr.put(editor, {ids: [it["id"]], "rootFolderPath": want, "moveFiles": True})
        new_path = want.rstrip("/") + "/" + name
        stale = [t for t in it.get("tags", [])
                 if any(t == at and path.startswith(r) for at, r in auto)
                 and not any(t == at and new_path.startswith(r) for at, r in auto)]
        if stale:
            arr.put(editor, {ids: [it["id"]], "tags": stale, "applyTags": "remove"})
        if app == "sonarr":
            arr.put(editor, {ids: [it["id"]], "seriesType": "anime" if cls == "anime" else "standard"})
        tag = (class_tags.get(cls) or "").lower()
        if tag in label_to_id:
            arr.put(editor, {ids: [it["id"]], "tags": [label_to_id[tag]], "applyTags": "add"})
        # the class's quality profile, so e.g. an anime movie gets the anime
        # profile before it is grabbed, not a release it will later replace
        pname = ((self.a.get("profiles") or {}).get(app) or {}).get(cls)
        if pname:
            pid = next((p["id"] for p in arr.get("/qualityprofile") if p["name"].lower() == pname.lower()), None)
            if pid is None:
                log.warning("audit: no %s quality profile named %r", app, pname)
            elif pid != it.get("qualityProfileId"):
                arr.put(editor, {ids: [it["id"]], "qualityProfileId": pid})

    def runtimes(self, app, seen):
        arr = self.apps.get(app)
        if not arr:
            return 0
        ratio = float(self.a["runtime_min_ratio"])
        n = 0
        if app == "radarr":
            for m in arr.get("/movie"):
                f = m.get("movieFile") or {}
                want, got = m.get("runtime") or 0, runtime_minutes((f.get("mediaInfo") or {}).get("runTime"))
                if want >= 20 and got is not None and got < want * ratio:
                    self._f(seen, "short:radarr:%s" % m["id"], "audit", "too_short", "error", m["title"],
                            "file runs %.0f min, the movie runs %d min: probably incomplete" % (got, want),
                            {"app": "radarr", "path": f.get("path")})
                    n += 1
            return n
        for s in arr.get("/series"):
            want = s.get("runtime") or 0
            if want < 10 or not (s.get("statistics") or {}).get("episodeFileCount"):
                continue
            for f in arr.get("/episodefile?seriesId=%d" % s["id"]):
                if f.get("seasonNumber") == 0:
                    continue
                got = runtime_minutes((f.get("mediaInfo") or {}).get("runTime"))
                if got is not None and got < want * ratio:
                    name = f.get("relativePath") or f.get("path")
                    self._f(seen, "short:sonarr:%s" % f["id"], "audit", "too_short", "error",
                            "%s: %s" % (s["title"], name.rsplit("/", 1)[-1]),
                            "file runs %.0f min, episodes run about %d min: probably incomplete" % (got, want),
                            {"app": "sonarr", "path": f.get("path")})
                    n += 1
        return n

    # seerr + health ------------------------------------------------------
    def seerr(self, seen):
        s = self.apps.get("seerr")
        if not s:
            return 0
        n = 0
        for kind in ("radarr", "sonarr"):
            servers = s.get("/settings/%s" % kind) or []
            if servers and not any(x.get("isDefault") and not x.get("is4k") for x in servers):
                self._f(seen, "seerr:nodefault:" + kind, "seerr", "config", "error",
                        "Seerr has no default %s server" % kind.title(),
                        "requests from other users are approved but never sent")
                n += 1
        stuck_after = time.time() - float(self.a["stuck_request_hours"]) * 3600
        reqs = s.get("/request?take=500&skip=0&filter=all").get("results", [])
        for r in reqs:
            media = r.get("media") or {}
            title = media.get("title") or "%s tmdb %s" % (r.get("type"), media.get("tmdbId"))
            created = r.get("createdAt") or ""
            try:
                ts = time.mktime(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            except ValueError:
                ts = time.time()
            if r.get("status") == 4:
                self._f(seen, "seerr:req:%s" % r["id"], "seerr", "failed_request", "error",
                        "Request #%s failed" % r["id"], "Seerr could not send it to Sonarr/Radarr",
                        {"tmdbId": media.get("tmdbId"), "type": r.get("type")})
                n += 1
            elif r.get("status") == 2 and media.get("status") in (1, None) and ts < stuck_after:
                self._f(seen, "seerr:req:%s" % r["id"], "seerr", "stuck_request", "error",
                        "Request #%s approved but not sent" % r["id"],
                        "approved %s and still not in Sonarr/Radarr" % created[:10],
                        {"tmdbId": media.get("tmdbId"), "type": r.get("type")})
                n += 1
        return n

    def health(self, seen):
        n = 0
        for name in ("sonarr", "radarr", "readarr"):
            arr = self.apps.get(name)
            if not arr:
                continue
            for h in arr.get("/health"):
                if h.get("type") not in ("error", "warning") or "update is available" in (h.get("message") or ""):
                    continue
                msg = h.get("message") or ""
                self._f(seen, "health:%s:%s" % (name, re.sub(r"\W+", "_", msg)[:80]), "health", "app_health",
                        h["type"], "%s: %s" % (name.title(), h.get("source") or "health"), msg)
                n += 1
        return n

    # run -------------------------------------------------------------------
    def place_now(self, app, item_id):
        """Webhook path: check one new title right away (no move limit)."""
        if app not in ("sonarr", "radarr"):
            return None
        with self.lock:
            moves = []
            n = self.placement(app, set(), moves, only_id=int(item_id))
        if moves:
            log.info("hook: %s %s moved: %s", app, item_id, moves)
        return {"misplaced": n, "moved": moves}

    def run_once(self):
        with self.lock:
            return self._run_once()

    def _run_once(self):
        seen, moves, summary = set(), [], {}
        for label, fn in (("placement_sonarr", lambda: self.placement("sonarr", seen, moves)),
                          ("placement_radarr", lambda: self.placement("radarr", seen, moves)),
                          ("runtime_sonarr", lambda: self.runtimes("sonarr", seen)),
                          ("runtime_radarr", lambda: self.runtimes("radarr", seen)),
                          ("seerr", lambda: self.seerr(seen)),
                          ("health", lambda: self.health(seen))):
            try:
                summary[label] = fn()
            except Exception as e:
                log.warning("audit %s failed: %s", label, e)
                summary[label] = "error: %s" % e
        # only clear old findings when every part ran (a failed part saw nothing)
        if not any(isinstance(v, str) for v in summary.values()):
            for source in ("audit", "seerr", "health"):
                self.state.resolve_missing(source, seen)
        summary["moved"] = moves
        self.last_run, self.last_summary = time.time(), summary
        self.state.event("audit", "audit done: %s" % summary)
        log.info("audit done: %s", summary)
        return summary
