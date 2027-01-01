"""Anime must have Japanese and English audio.

Each run lists the anime episodes and movies whose file lacks one of the two
(from Sonarr/Radarr's own ffprobe reading) and, depending on `mode`:

  report   only lists them on the status page.
  preview  also runs interactive searches and logs what it would grab.
  fetch    grabs it.

A dual-audio release Sonarr/Radarr themselves approve goes through them and
replaces the file. When there is none, a one-language copy of what is missing
(English first) is sent to SABnzbd in Arbiter's own category, checked with
ffprobe, and put in a second folder that Plex reads as another version of the
same episode. Sonarr and Radarr never see that folder. When the main file
later has both languages, the second copy is moved to a recycle folder.

Names lie ("DUAL" is often Portuguese plus Japanese) and Sonarr/Radarr delete
the file they replace. So before Arbiter has them grab anything, it keeps a
copy of every file that release could replace, reads the new file's real
tracks, and puts the old one back if something was lost.

Unmonitored episodes are never searched: that is how one is left alone."""
import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone

from . import releases, tracks
from .clients import ApiError, fetch

log = logging.getLogger("arbiter.dualaudio")

VIDEO = (".mkv", ".mp4", ".m4v", ".avi", ".ts")
JOB_PREFIX = "arbiter-"
# only download folders with a job's own name are ever deleted (not the "arbiter-anime" category folder)
JOB_RE = re.compile(r"^arbiter-(ep|movie)-\d+-\d+(\.\d+)?$")
WANT = set(releases.WANT)
NAMES = {"eng": "English", "jpn": "Japanese"}
DAY = 86400

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS dual_searched (key TEXT PRIMARY KEY, at REAL)",
    "CREATE TABLE IF NOT EXISTS dual_log (at REAL, what TEXT)",           # 'search' | 'grab', for the daily caps
    "CREATE TABLE IF NOT EXISTS dual_jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, started REAL)",
    "CREATE TABLE IF NOT EXISTS dual_second (key TEXT, lang TEXT, path TEXT, size INTEGER, added REAL, "
    "PRIMARY KEY (key, lang))",
    "CREATE TABLE IF NOT EXISTS dual_bad (title TEXT PRIMARY KEY, why TEXT, at REAL)",
    "CREATE TABLE IF NOT EXISTS dual_relabel (path TEXT PRIMARY KEY, data TEXT, since REAL)",
)


def langs_of(media_info):
    """'jpn/eng' -> {'jpn','eng'}; None when the file can't be trusted to say."""
    raw = [x.strip() for x in ((media_info or {}).get("audioLanguages") or "").split("/") if x.strip()]
    got = {tracks.norm_lang(x) for x in raw}
    if not got or ("und" in got and not WANT <= got):
        return None
    return got


def clock_seconds(text):
    """Sonarr's runTime '23:40' or '1:54:02' -> seconds."""
    try:
        total = 0
        for part in str(text).split(":"):
            total = total * 60 + float(part)
        return total
    except ValueError:
        return 0


def when(iso):
    try:
        return datetime.strptime((iso or "")[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0


def clean_name(text):
    return re.sub(r'[\\/:*?"<>|]+', " ", text or "").strip(" .")[:120]


LABELS = ("quality", "languages", "releaseGroup", "sceneName")


def labels_of(file_record):
    """What Sonarr/Radarr knew about a file and cannot read back from the file itself."""
    return {k: file_record[k] for k in LABELS if file_record.get(k)}


def resolution_of(file_record):
    return (((file_record.get("quality") or {}).get("quality") or {}).get("resolution")) or 0


def ffprobe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                       capture_output=True, timeout=120)
    if r.returncode:
        raise ValueError("ffprobe failed: %s" % r.stderr[-200:].decode(errors="replace"))
    return json.loads(r.stdout)


def check_copy(path, lang, runtime, probe=ffprobe):
    """-> (languages, None) when the download is what it claimed, else (None, why)."""
    try:
        info = probe(path)
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    streams = info.get("streams") or []
    audio, subs = tracks.embedded(streams)
    got = {l for l, _ in audio}
    if lang not in got:
        return None, "no %s audio (has %s)" % (NAMES[lang], "/".join(sorted(got)) or "none")
    seconds = float((info.get("format") or {}).get("duration") or 0)
    if runtime and abs(seconds - runtime) > max(90, runtime * 0.08):
        return None, "wrong length: %d min, expected %d min" % (seconds / 60, runtime / 60)
    if lang == "jpn" and "eng" not in got:
        sidecar = any(l in ("eng", "und") and not forced for _, l, forced in tracks.sidecars(path))
        if not sidecar and not any(l == "eng" and not forced for l, forced, *_ in subs):
            return None, "Japanese copy without English subtitles"
    return got, None


class DualAudio:
    def __init__(self, prof, state, apps, probe=ffprobe, get=fetch, free=None):
        self.cfg = prof["dualaudio"]
        self.roots = prof["audit"].get("roots", {})
        self.state = state
        self.apps = apps
        self.probe = probe
        self.get = get
        self.free = free or (lambda p: shutil.disk_usage(p).free)
        self.sleep = time.sleep
        self.summary = {}
        self.failed = set()
        self.items = []
        for sql in SCHEMA:
            state.q(sql)

    def enabled(self):
        return bool(self.cfg.get("enabled"))

    @property
    def mode(self):
        return self.cfg.get("mode", "report")

    # what is missing ------------------------------------------------------
    def scan(self):
        """Every anime episode/movie that has a file, as plain dicts."""
        items = []
        for app, one in (("sonarr", self._series), ("radarr", self._movies)):
            root = (self.roots.get(app) or {}).get("anime")
            if app in self.apps and root:
                items += one(root.rstrip("/") + "/")
        return items

    def _series(self, root):
        arr, out = self.apps["sonarr"], []
        for s in arr.get("/series"):
            if not s.get("path", "").startswith(root) or (s.get("originalLanguage") or {}).get("name") != "Japanese":
                continue
            files = {f["id"]: f for f in arr.get("/episodefile?seriesId=%d" % s["id"])}
            if not files:
                continue
            for e in arr.get("/episode?seriesId=%d" % s["id"]):
                f = files.get(e.get("episodeFileId"))
                if not f or (e.get("seasonNumber", 0) == 0 and not self.cfg.get("specials")):
                    continue
                info = f.get("mediaInfo") or {}
                out.append({
                    "key": "ep:%d" % e["id"], "app": "sonarr", "arr_id": e["id"], "series_id": s["id"],
                    "season": e["seasonNumber"], "episode": e["episodeNumber"], "title": s["title"],
                    "name": e.get("title"), "folder": os.path.basename(s["path"].rstrip("/")),
                    "wanted": bool(s.get("monitored", True) and e.get("monitored")),
                    "path": f.get("path"), "size": f.get("size") or 0, "labels": labels_of(f), "resolution": resolution_of(f),
                    "aired": when(e.get("airDateUtc")), "file_id": f["id"], "langs": langs_of(info),
                    "runtime": clock_seconds(info.get("runTime"))})
        return out

    def _movies(self, root):
        out = []
        for m in self.apps["radarr"].get("/movie"):
            f = m.get("movieFile") or {}
            if not f or not m.get("path", "").startswith(root) \
                    or (m.get("originalLanguage") or {}).get("name") != "Japanese":
                continue
            info = f.get("mediaInfo") or {}
            out.append({
                "key": "movie:%d" % m["id"], "app": "radarr", "arr_id": m["id"], "title": m["title"],
                "year": m.get("year"), "folder": os.path.basename(m["path"].rstrip("/")),
                "path": f.get("path"), "size": f.get("size") or 0, "labels": labels_of(f), "resolution": resolution_of(f),
                "wanted": bool(m.get("monitored")), "aired": when(m.get("digitalRelease") or m.get("inCinemas")),
                "file_id": f.get("id"), "langs": langs_of(info), "runtime": clock_seconds(info.get("runTime"))})
        return out

    # second copies --------------------------------------------------------
    def seconds(self):
        """{key: {lang: (path, size)}}, forgetting copies that are gone from disk."""
        out = {}
        for key, lang, path, size in self.state.q("SELECT key, lang, path, size FROM dual_second"):
            if not os.path.exists(path):
                self.state.q("DELETE FROM dual_second WHERE key=? AND lang=?", (key, lang))
                continue
            out.setdefault(key, {})[lang] = (path, size)
        return out

    def retire(self, items):
        """Drop second copies the main file has made unnecessary."""
        by_key = {i["key"]: i for i in items}
        for key, copies in self.seconds().items():
            item = by_key.get(key)
            if not item or not item["langs"]:
                continue
            if not any(l in item["langs"] or WANT <= item["langs"] for l in copies):
                continue
            main = self.local(item["path"])
            try:                                        # the listing can be stale: read the file itself
                real = self.inspect_copy(main)[0] if main and os.path.isfile(main) else set()
            except (ValueError, OSError, subprocess.SubprocessError):
                real = set()
            for lang, (path, _) in copies.items():
                if lang in real or WANT <= real:
                    self._recycle(path)
                    self.state.q("DELETE FROM dual_second WHERE key=? AND lang=?", (key, lang))
                    self.state.event("dualaudio", "%s now has %s: recycled %s" % (
                        item["title"], "/".join(sorted(real)), os.path.basename(path)))

    def _recycle(self, path):
        day = os.path.join(self.cfg["recycle_root"], time.strftime("%Y-%m-%d"))
        os.makedirs(day, exist_ok=True)
        stem = os.path.splitext(path)[0]
        folder = os.path.dirname(path)
        base = self.cfg["second_root"].rstrip("/")
        for name in os.listdir(folder):
            full = os.path.join(folder, name)
            if full == path or full.startswith(stem + "."):
                shutil.move(full, os.path.join(day, name))
        # tidy the emptied season and show folders, never shows/ or movies/ themselves
        while folder.startswith(base + "/") and os.path.dirname(folder) != base and not os.listdir(folder):
            os.rmdir(folder)
            folder = os.path.dirname(folder)

    def purge_recycle(self):
        root, keep = self.cfg["recycle_root"], float(self.cfg["recycle_days"])
        if not os.path.isdir(root):
            return
        for day in os.listdir(root):
            try:
                age = (datetime.now() - datetime.strptime(day, "%Y-%m-%d")).days
            except ValueError:
                continue                                # not one of ours
            if age > keep:
                shutil.rmtree(os.path.join(root, day), ignore_errors=True)

    # keeping what a grab may replace ---------------------------------------
    def local(self, app_path):
        """Sonarr/Radarr's path -> the same file where Arbiter may write."""
        for app_root, mine in self.cfg["write_roots"].items():
            if (app_path or "").startswith(app_root.rstrip("/") + "/"):
                return mine.rstrip("/") + app_path[len(app_root.rstrip("/")):]
        return None

    def keep(self, files):
        """Copy each file (and its subtitles) aside; -> job entries. Raises when
        that is not possible, and then nothing may be grabbed."""
        folder = os.path.join(self.cfg["recycle_root"], "keeping", "%d" % (time.time() * 1000))
        out = {}
        try:
            for n, item in enumerate(files):
                if item["path"] in out:                  # one file, two episodes
                    out[item["path"]]["keys"].append(item["key"])
                    continue
                source = self.local(item["path"])
                if not source or not os.path.isfile(source):
                    raise OSError("cannot read %s (is the add-on compose file in use?)" % item["path"])
                if not os.access(os.path.dirname(source), os.W_OK):
                    raise OSError("cannot write next to %s, so it could not be put back" % item["path"])
                dest = os.path.join(folder, str(n))
                os.makedirs(dest, exist_ok=True)
                names = [source] + [p for p, _, _ in tracks.sidecars(source)]
                for name in names:
                    shutil.copy2(name, os.path.join(dest, os.path.basename(name)))
                if os.path.getsize(os.path.join(dest, os.path.basename(source))) != os.path.getsize(source):
                    raise OSError("the copy of %s is incomplete" % item["path"])
                out[item["path"]] = {"keys": [item["key"]], "file_id": item["file_id"], "path": item["path"],
                                     "kept": dest, "arr_id": item["arr_id"], "series_id": item.get("series_id"),
                                     "size": os.path.getsize(source), "title": item["title"],
                                     "labels": item.get("labels") or {}}
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return list(out.values())

    def _release(self, entry):
        """The old file is no longer needed: recycle it (purged after recycle_days)."""
        day = os.path.join(self.cfg["recycle_root"], time.strftime("%Y-%m-%d"))
        os.makedirs(day, exist_ok=True)
        for name in os.listdir(entry["kept"]):
            shutil.move(os.path.join(entry["kept"], name), os.path.join(day, name))
        self._drop(entry)

    def _drop(self, entry):
        shutil.rmtree(entry["kept"], ignore_errors=True)
        try:
            os.rmdir(os.path.dirname(entry["kept"]))
        except OSError:
            pass                                        # other files of the same grab

    def inspect_copy(self, path):
        """-> (audio languages, has full English subtitles, seconds)."""
        info = self.probe(path)
        audio, subs = tracks.embedded(info.get("streams") or [])
        english = any(l == "eng" and not forced for l, forced, *_ in subs) \
            or any(l in ("eng", "und") and not forced for _, l, forced in tracks.sidecars(path))
        return {l for l, _ in audio}, english, float((info.get("format") or {}).get("duration") or 0)

    def verdict(self, entry, new_path):
        """'good', or why the old file must come back."""
        old = os.path.join(entry["kept"], os.path.basename(entry["path"]))
        try:
            had, had_subs, had_seconds = self.inspect_copy(old)
            got, subs, seconds = self.inspect_copy(new_path)
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            return "the new file cannot be read: %s" % e
        lost = (had & WANT) - got
        if lost:
            return "the new file lost %s audio" % " and ".join(NAMES[l] for l in sorted(lost))
        if had_seconds and abs(seconds - had_seconds) > max(90, had_seconds * 0.08):
            return "the new file has another length (%d min, was %d)" % (seconds / 60, had_seconds / 60)
        if had_subs and not subs and "eng" not in had:
            return "the new file lost the English subtitles"
        if not WANT <= got:
            return "the new file does not have both English and Japanese audio"
        return "good"

    def restore(self, app, entry, new_id):
        """Put a kept file back and have Sonarr/Radarr read it again."""
        arr, target = self.apps[app], self.local(entry["path"])
        if new_id:
            arr.delete("/%s/%d" % ("episodefile" if app == "sonarr" else "moviefile", new_id))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        for name in os.listdir(entry["kept"]):
            to = os.path.join(os.path.dirname(target), name)
            shutil.copy2(os.path.join(entry["kept"], name), to + ".partial")
            os.replace(to + ".partial", to)
            try:
                os.chown(to, self.cfg.get("uid", 99), self.cfg.get("gid", 100))
                os.chmod(to, 0o666)
            except OSError:
                pass
        if app == "sonarr":
            arr.post("/command", {"name": "RescanSeries", "seriesId": entry["series_id"]})
        else:
            arr.post("/command", {"name": "RescanMovie", "movieId": entry["arr_id"]})
        self._drop(entry)
        if entry.get("labels"):
            data = {"app": app, "owner": entry["series_id"] if app == "sonarr" else entry["arr_id"],
                    "labels": entry["labels"]}
            self.state.q("INSERT OR REPLACE INTO dual_relabel VALUES(?,?,?)",
                         (entry["path"], json.dumps(data), time.time()))
            self.relabel(wait=int(self.cfg.get("relabel_wait", 90)))

    def relabel(self, wait=0):
        """A rescan guesses quality from the file name: give restored files their own labels again."""
        for path, data, since in self.state.q("SELECT path, data, since FROM dual_relabel"):
            data = json.loads(data)
            kind, query = ("episodefile", "seriesId") if data["app"] == "sonarr" else ("moviefile", "movieId")
            arr = self.apps.get(data["app"])
            if not arr:
                continue
            done = False
            for attempt in range(wait // 5 + 1):
                if attempt:
                    self.sleep(5)
                try:
                    found = [f for f in arr.get("/%s?%s=%d" % (kind, query, data["owner"])) if f.get("path") == path]
                    if found:
                        arr.put("/%s/bulk" % kind, [dict(data["labels"], id=found[0]["id"])])
                        done = True
                        break
                except Exception as e:
                    log.warning("relabel %s: %s", path, e)
            if done or time.time() - since > DAY:
                self.state.q("DELETE FROM dual_relabel WHERE path=?", (path,))
                if not done:
                    self.state.event("dualaudio", "check the quality label of %s: it could not be set back" % path)

    # jobs -----------------------------------------------------------------
    def jobs(self):
        return [dict(json.loads(d), id=i, started=t)
                for i, d, t in self.state.q("SELECT id, data, started FROM dual_jobs")]

    def _add_job(self, data):
        self.state.q("INSERT INTO dual_jobs(data, started) VALUES(?,?)", (json.dumps(data), time.time()))
        self.state.q("INSERT INTO dual_log VALUES(?, 'grab')", (time.time(),))

    def _end_job(self, job, bad=None):
        if bad:
            self.state.q("INSERT OR REPLACE INTO dual_bad VALUES(?,?,?)", (job["release"], bad[:300], time.time()))
            self.state.event("dualaudio", "gave up on %s: %s" % (job["release"], bad))
        self.state.q("DELETE FROM dual_jobs WHERE id=?", (job["id"],))

    def check_jobs(self, items):
        jobs = self.jobs()
        if not jobs:
            return
        by_key = {i["key"]: i for i in items}
        history = {}
        if "sabnzbd" in self.apps and any(j["kind"] == "second" for j in jobs):
            slots = self.apps["sabnzbd"].api(mode="history", limit=500).get("history", {}).get("slots", [])
            history = {s["nzo_id"]: s for s in slots}
        timeout = float(self.cfg["job_timeout_hours"]) * 3600
        for job in jobs:
            old = time.time() - job["started"] > timeout
            if job["kind"] == "dual":                    # Sonarr/Radarr import it; watch the files change
                self._check_dual(job, by_key, old)
                continue
            slot = history.get(job["nzo"])
            if slot and slot.get("status") == "Completed":
                self._import(job, slot, by_key)
            elif slot and slot.get("status") == "Failed":
                self._end_job(job, "download failed: %s" % slot.get("fail_message"))
            elif old:
                self._end_job(job, "download did not finish")

    def _check_dual(self, job, by_key, old):
        """Judge every file the grab replaced; give up waiting after job_timeout_hours."""
        waiting, bad = [], job.get("bad")
        for entry in job.get("files", []):
            item = next((by_key[k] for k in entry["keys"] if k in by_key), None)
            target = self.local(entry["path"])
            if item and item["file_id"] != entry["file_id"]:
                new = self.local(item["path"])
                why = self.verdict(entry, new) if new and os.path.isfile(new) else None
                if why is None:                          # still being moved
                    why = "the new file is missing" if old else None
                    if not why:
                        waiting.append(entry)
                        continue
                if why == "good":
                    self._release(entry)
                    continue
                if self._try_restore(job["app"], entry, item["file_id"], why):
                    bad = bad or why
                else:
                    entry["restoring"] = True            # try again next run, without waiting
                    waiting.append(entry)
            elif not old and not entry.get("restoring"):
                waiting.append(entry)
            elif target and os.path.isfile(target) and os.path.getsize(target) == entry["size"]:
                self._drop(entry)                        # never replaced: the original is where it was
                bad = bad or "no dual-audio file arrived"
            elif not self._try_restore(job["app"], entry, None, "the old file is gone and nothing replaced it"):
                waiting.append(entry)
        if waiting:
            data = {k: v for k, v in job.items() if k not in ("id", "started")}
            data.update(files=waiting, bad=bad)
            self.state.q("UPDATE dual_jobs SET data=? WHERE id=?", (json.dumps(data), job["id"]))
        else:
            self._end_job(job, bad)

    def _try_restore(self, app, entry, new_id, why):
        try:
            self.restore(app, entry, new_id)
        except Exception as e:
            log.error("could not restore %s: %s", entry["path"], e)
            self.state.event("dualaudio", "COULD NOT restore %s, the old file is in %s: %s"
                             % (entry["path"], entry["kept"], e))
            return False
        self.state.event("dualaudio", "put the old %s back: %s" % (os.path.basename(entry["path"]), why))
        return True

    def locate(self, storage):
        """SABnzbd's path for a finished job -> the same folder under sab_done."""
        parts = [p for p in (storage or "").replace("\\", "/").split("/") if p]
        for n, part in enumerate(parts):
            if JOB_RE.match(part):
                for start in range(n + 1):               # longest matching tail first
                    path = os.path.join(self.cfg["sab_done"], *parts[start:n + 1])
                    if os.path.isdir(path):
                        return path
        return None

    def _import(self, job, slot, by_key):
        folder = self.locate(slot.get("storage"))
        if not folder:
            log.warning("finished download not found under %s: %s", self.cfg["sab_done"], slot.get("storage"))
            if time.time() - job["started"] > float(self.cfg["job_timeout_hours"]) * 3600:
                self._end_job(job, "finished download not found")
            return
        videos = sorted((os.path.join(d, f) for d, _, fs in os.walk(folder) for f in fs
                         if f.lower().endswith(VIDEO) and "sample" not in f.lower()),
                        key=os.path.getsize, reverse=True)
        wanted = [by_key[w["key"]] for w in job["items"] if w["key"] in by_key]
        lang, placed, why, failed = job["lang"], 0, "no video file for these episodes", False
        for video, item in self._match(videos, wanted, bool(job.get("pack"))):
            if not item["langs"] or lang in item["langs"] or lang in self.seconds().get(item["key"], {}):
                placed += 1                             # no longer needed
                continue
            got, why_not = check_copy(video, lang, item["runtime"], self.probe)
            if not got:
                why, failed = why_not, True
                continue
            self._place(video, item, lang)
            placed += 1
        shutil.rmtree(folder, ignore_errors=True)       # ours: locate() only returns job folders
        self._end_job(job, why if failed or not placed else None)

    def _match(self, videos, items, pack):
        """(video, item) pairs. A single grab is the biggest video; a pack is
        matched file by file with Sonarr's own name parser."""
        if not pack:
            return [(videos[0], items[0])] if videos and items else []
        out, taken = [], set()
        for video in videos:
            parsed = self.apps["sonarr"].parse(os.path.basename(video))
            series = (parsed.get("series") or {}).get("id")
            ids = {e.get("id") for e in parsed.get("episodes") or []}
            for item in items:
                if item["series_id"] == series and item["arr_id"] in ids and item["key"] not in taken:
                    out.append((video, item))
                    taken.add(item["key"])
        return out

    def destination(self, item, lang, ext):
        base = self.cfg["second_root"]
        tag = "[%s audio]" % NAMES[lang]
        if item["app"] == "radarr":
            return os.path.join(base, "movies", item["folder"], "%s (%s) %s%s" % (
                clean_name(item["title"]), item.get("year"), tag, ext))
        name = "%s - S%02dE%02d - %s %s%s" % (clean_name(item["title"]), item["season"], item["episode"],
                                            clean_name(item.get("name")), tag, ext)
        return os.path.join(base, "shows", item["folder"], "Season %d" % item["season"], name)

    def _place(self, video, item, lang):
        dest = self.destination(item, lang, os.path.splitext(video)[1].lower())
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        moves = [(video, dest)]
        for sub, _, _ in tracks.sidecars(video):
            moves.append((sub, os.path.splitext(dest)[0] + sub[len(os.path.splitext(video)[0]):]))
        for src, to in moves:
            shutil.move(src, to + ".partial")
            os.replace(to + ".partial", to)
        self._share([to for _, to in moves])
        self.state.q("INSERT OR REPLACE INTO dual_second VALUES(?,?,?,?,?)",
                     (item["key"], lang, dest, os.path.getsize(dest), time.time()))
        self.state.event("dualaudio", "added %s copy: %s" % (NAMES[lang], os.path.basename(dest)))

    def _share(self, paths):
        """Unraid shares belong to nobody:users; Plex and Wizard must be able to read and remove."""
        uid, gid = self.cfg.get("uid", 99), self.cfg.get("gid", 100)
        top = self.cfg["second_root"].rstrip("/")
        for path in paths:
            while path.startswith(top + "/"):
                try:
                    os.chmod(path, 0o777 if os.path.isdir(path) else 0o666)
                    os.chown(path, uid, gid)
                except OSError:
                    pass
                path = os.path.dirname(path)

    # searching ------------------------------------------------------------
    def used(self, what):
        return self.state.q("SELECT COUNT(*) FROM dual_log WHERE what=? AND at > ?",
                            (what, time.time() - DAY), one=True)[0]

    def due(self, key, waiting):
        return time.time() >= waiting.get(key, 0)

    def waiting(self):
        """{key: when it may be searched again}. Kept per mode, so a preview does not hold back the real fetch."""
        prefix = self.mode + " "
        return {k[len(prefix):]: at for k, at in self.state.q("SELECT key, at FROM dual_searched")
                if k.startswith(prefix)}

    def stamp(self, key, aired, failed=False):
        """After a search: wait days for something new, or only hours if a grab failed."""
        if failed:
            wait = float(self.cfg["retry_hours"]) * 3600
        else:
            fresh = time.time() - aired < float(self.cfg["new_days"]) * DAY
            wait = float(self.cfg["new_recheck_days"] if fresh else self.cfg["recheck_days"]) * DAY
        self.state.q("INSERT OR REPLACE INTO dual_searched VALUES(?,?)", (self.mode + " " + key, time.time() + wait))

    def allowed(self, item):
        """`only` narrows searching to the titles or episodes it names (for trying it out)."""
        only = {x.casefold() for x in self.cfg.get("only") or []}
        if not only:
            return True
        names = [item["title"]]
        if item["app"] == "sonarr":
            names.append("%s S%02dE%02d" % (item["title"], item["season"], item["episode"]))
        return any(n.casefold() in only for n in names)

    def queue(self, items, copies, busy):
        """What to search now: English gaps first, then newest aired."""
        waiting = self.waiting()
        out = [i for i in items if i["wanted"] and i["langs"] and not WANT <= i["langs"]
               and self.allowed(i) and i["key"] not in busy and "dual" not in copies.get(i["key"], {}) and self.due(i["key"], waiting)]
        out.sort(key=lambda i: ("eng" in i["langs"] | set(copies.get(i["key"], {})), -i["aired"]))
        return out

    def room_for(self, size):
        """Why a download of `size` bytes may not start, or None."""
        floor = float(self.cfg["min_free_gb"]) * 1e9
        for path in (self.cfg["second_root"], self.cfg["sab_done"]):
            if not os.path.isdir(path):
                return "%s is not mounted" % path
            if self.free(path) - 2 * size < floor:
                return "less than %s GB would stay free on %s" % (self.cfg["min_free_gb"], path)
        return None

    def work(self, items):
        jobs = self.jobs()
        busy = {w["key"] for j in jobs for w in j["items"]}
        copies = self.seconds()
        todo = self.queue(items, copies, busy)
        slots = int(self.cfg["max_active"]) - len(jobs)
        searches = 0
        done = set()
        fetching = self.mode == "fetch"
        for item in todo:
            if item["key"] in done:
                continue
            if searches >= int(self.cfg["searches_per_run"]) or self.used("search") >= int(self.cfg["searches_per_day"]) \
                    or (fetching and (slots <= 0 or self.used("grab") >= int(self.cfg["grabs_per_day"]))):
                break
            group, season_key = [item], None
            if item["app"] == "sonarr":
                season = [i for i in todo if i["app"] == "sonarr" and i["series_id"] == item["series_id"]
                          and i["season"] == item["season"] and i["key"] not in done]
                key = "season:%d:%d" % (item["series_id"], item["season"])
                if self.cfg.get("season_search") and len(season) >= int(self.cfg["season_search_from"]) \
                        and self.due(key, self.waiting()):
                    group, season_key = season, key
                    path = "/release?seriesId=%d&seasonNumber=%d" % (item["series_id"], item["season"])
                else:
                    path = "/release?episodeId=%d" % item["arr_id"]
            else:
                path = "/release?movieId=%d" % item["arr_id"]
            searches += 1
            self.state.q("INSERT INTO dual_log VALUES(?, 'search')", (time.time(),))
            try:
                results = self.apps[item["app"]].search(path)
            except ApiError as e:
                # one slow or broken search must not stop the others, or be first again next run
                keys = [i["key"] for i in group] if season_key else [item["key"]]
                for key in keys + ([season_key] if season_key else []):
                    self.stamp(key, item["aired"], failed=True)
                done |= set(keys)
                self.state.event("dualaudio", "search failed for %s: %s" % (item["title"], e))
                log.warning("search failed for %s: %s", item["title"], e)
                continue
            self.failed = set()
            slots, handled = self._choose(group, results, copies, slots)
            done |= handled
            if season_key:
                # episodes no pack covered get their own search in a later run
                self.stamp(season_key, max(i["aired"] for i in group), failed=bool(self.failed))
                for i in group:
                    if i["key"] in handled | self.failed:
                        self.stamp(i["key"], i["aired"], failed=i["key"] in self.failed)
                done |= self.failed
            else:
                self.stamp(item["key"], item["aired"], failed=item["key"] in self.failed)
                done.add(item["key"])
        return searches

    def _choose(self, group, results, copies, slots):
        """Grab the best release(s) from one search. -> (slots left, keys handled)."""
        limits = {"blocked_formats": {x.lower() for x in self.cfg["blocked_formats"]},
                  "bad_titles": {t for t, in self.state.q("SELECT title FROM dual_bad")},
                  "max_resolution": int(self.cfg["max_resolution"])}
        handled = set()

        def have(item):
            return item["langs"] | set(copies.get(item["key"], {}))

        def wanted_from(pack, lang):
            return [i for i in group if i["key"] not in handled and releases.covers(pack, i)
                    and (lang == "dual" or lang not in have(i))]

        def worth(lang):
            """Leave out packs that would mostly fetch episodes nobody is missing."""
            return [r for r in results if not r.get("fullSeason")
                    or len(wanted_from(r, lang)) >= int(self.cfg["season_search_from"])]

        for item in group:
            if item["key"] in handled or (slots <= 0 and self.mode == "fetch"):
                continue
            found, lang = releases.pick_dual(
                worth("dual"), item, float(self.cfg["min_size_ratio"]), **limits), "dual"
            if not found and self.cfg.get("second_copies", True):
                for lang in releases.WANT:              # English first
                    if lang not in have(item):
                        found = releases.pick_single(worth(lang), item, lang,
                                                     float(self.cfg["max_second_gb_per_episode"]) * 1e9, **limits)
                    if found:
                        break
            if not found:
                continue
            pack = bool(found.get("fullSeason"))
            mine = wanted_from(found, lang) if pack else [item]
            if self._grab(item["app"], found, lang, mine, pack):
                slots -= 1
                handled |= {i["key"] for i in mine}
        return slots, handled

    def covered(self, r, item):
        """Every file a dual release could replace, not only the ones being looked for."""
        if not r.get("fullSeason"):
            return [item]
        return [i for i in self.items if i["app"] == item["app"] and releases.covers(r, i)]

    def _grab(self, app, r, lang, items, pack):
        title, size = r["title"], r.get("size") or 0
        what = "%s for %s%s" % (title, items[0]["title"], " (%d episodes)" % len(items) if pack else "")
        if self.mode != "fetch":
            self.state.event("dualaudio", "would grab (%s, %.1f GB): %s" % (lang, size / 1e9, what))
            return True
        files = self.covered(r, items[0]) if lang == "dual" else []
        old_size = sum(f["size"] for f in files)
        why = self.room_for(size)
        if not why and lang == "dual" and (not os.path.isdir(self.cfg["recycle_root"])
                                           or self.free(self.cfg["recycle_root"]) - old_size
                                           < float(self.cfg["min_free_gb"]) * 1e9):
            why = "no room to keep the old file in %s" % self.cfg["recycle_root"]
        if not why and lang != "dual":
            total = self.state.q("SELECT COALESCE(SUM(size),0) FROM dual_second", one=True)[0]
            if total + size > float(self.cfg["max_second_total_gb"]) * 1e9:
                why = "second copies would pass %s GB" % self.cfg["max_second_total_gb"]
        if why:
            self.state.event("dualaudio", "not grabbing %s: %s" % (title, why))
            return False
        job = {"kind": "dual" if lang == "dual" else "second", "app": app, "release": title, "lang": lang,
               "pack": pack, "items": [{"key": i["key"], "file_id": i["file_id"]} for i in items]}
        if lang == "dual":
            try:
                job["files"] = self.keep(files)
            except OSError as e:
                self.failed |= {i["key"] for i in items}
                self.state.event("dualaudio", "not grabbing %s: %s" % (title, e))
                return False
        try:
            if lang == "dual":
                self.apps[app].post("/release", {"guid": r["guid"], "indexerId": r["indexerId"]})
            else:
                name = "%s%s-%d" % (JOB_PREFIX, items[0]["key"].replace(":", "-"), int(time.time()))
                job["nzo"] = self.apps["sabnzbd"].add_nzb(self.get(r["downloadUrl"]), name, self.cfg["category"])
        except Exception as e:
            # the indexer or app said no this time: the release itself is not known to be bad
            self.failed |= {i["key"] for i in items}
            for entry in job.get("files", []):
                self._drop(entry)
            self.state.event("dualaudio", "could not grab %s: %s" % (title, e))
            log.warning("grab failed: %s: %s", title, e)
            return False
        self._add_job(job)
        self.state.event("dualaudio", "grabbed (%s, %.1f GB): %s" % (lang, size / 1e9, what))
        return True

    # one run ----------------------------------------------------------------
    def report(self, items):
        copies = self.seconds()
        shows, counts = {}, {"complete": 0, "no_english": 0, "no_japanese": 0, "neither": 0, "unknown": 0,
                           "two_copies": 0}
        for i in items:
            if not i["langs"]:
                counts["unknown"] += 1
                continue
            missing = WANT - i["langs"]
            if not missing:
                counts["complete"] += 1
                continue
            if missing <= set(copies.get(i["key"], {})):
                counts["two_copies"] += 1
            kind = "neither" if len(missing) == 2 else "no_english" if "eng" in missing else "no_japanese"
            counts[kind] += 1
            shows.setdefault((i["app"], i["title"]), {}).setdefault(kind, []).append(i)
        seen = set()
        for (app, title), kinds in shows.items():
            key = "dualaudio:%s:%s" % (app, title)
            seen.add(key)
            text = ", ".join("%d %s" % (len(v), k.replace("_", " ")) for k, v in sorted(kinds.items()))
            left = sum(1 for v in kinds.values() for i in v if not i["wanted"])
            two = sum(1 for v in kinds.values() for i in v if copies.get(i["key"]))
            text += "; %d with a second copy" % two if two else ""
            text += "; %d unmonitored, left alone" % left if left else ""
            self.state.upsert_finding(key, "dualaudio", "missing_audio", "info", title, text, counts)
        self.state.resolve_missing("dualaudio", seen)
        self.summary = counts
        return counts

    def run_once(self):
        items = self.items = self.scan()
        self.relabel()
        self.check_jobs(items)          # in every mode: an old file may be waiting to be put back
        if self.mode == "fetch":
            self.retire(items)
            self.purge_recycle()
        counts = self.report(items)
        if self.mode != "report":
            self.work(items)
        self.state.q("DELETE FROM dual_log WHERE at < ?", (time.time() - 2 * DAY,))
        return counts
