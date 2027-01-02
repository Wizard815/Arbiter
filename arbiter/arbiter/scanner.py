"""Walks the library, quick-checks each file with Media Doctor's checks and
sends damaged files to Unmanic's repair library.

Every file is checked once, then again after `recheck_days` or when its
size or modified time changes. Each day `deep_checks_per_day` healthy files
(the ones fully checked longest ago) are also sent to Unmanic, where Media
Doctor decodes them end to end, so over time the whole library gets a full
check without ever swamping the server."""
import json
import logging
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import doctor  # media_doctor/lib/doctor.py, copied into the image

from . import tracks

log = logging.getLogger("arbiter.scan")

SERIOUS = set(doctor.SERIOUS) | {"index", "unreadable"}


def summarize(findings):
    parts = []
    for f in findings:
        where = "stream %s" % f["stream"] if f.get("stream") is not None else "container"
        parts.append("%s in %s x%d" % (f["kind"], where, f["count"]))
    return ", ".join(parts)


def video_codec(streams):
    """Codec of the main video stream (cover art is skipped)."""
    for s in streams or []:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            return s.get("codec_name") or "unknown"
    return "none"


def classify_findings(findings):
    kinds = {f["kind"] for f in findings}
    if kinds & SERIOUS:
        return "damaged"
    if "no_audio" in kinds:
        return "no_audio"
    return "clean"


def repaired_this(mtime, queued_at, now=None):
    """Was the repair queued at `queued_at` a repair of the file as it is now?"""
    return (now or time.time()) - queued_at < 14 * 86400 and mtime <= queued_at + 86400


class Scanner:
    def __init__(self, prof, state, unmanic, gate, redownloader=None):
        self.p = prof["scan"]
        self.u = prof["unmanic"]
        self.state = state
        self.unmanic = unmanic
        self.gate = gate          # callable -> True when the governor allows work
        self.exts = {e.strip().lower().lstrip(".") for e in self.p["extensions"].split(",") if e.strip()}
        self.cfg = dict(doctor.DEFAULTS, check="quick", fix=False,
                        decode_threads=int(self.p.get("decode_threads", 4)))  # keep each check light
        self.progress = {"pass_started": None, "seen": 0, "checked": 0, "skipped_busy": 0, "current": []}
        self.redl = redownloader
        self.retry_after = float(self.p.get("recheck_after_repair_hours", 2)) * 3600
        self.t = prof.get("transcode", {})
        self.t_codecs = {c.lower() for c in self.t.get("codecs", [])}
        # longest root first so /library/anime-show never matches /library/anime
        self.t_libs = sorted(((r.rstrip("/") + "/", int(i)) for r, i in self.t.get("libraries", {}).items()),
                             key=lambda x: -len(x[0]))
        self.k = prof.get("tracks", {})
        self._open_tracks = set()
        self.stop = False

    # which files ---------------------------------------------------------
    def files(self):
        for root in self.p["roots"]:
            for dirpath, dirs, names in os.walk(root):
                dirs[:] = sorted(d for d in dirs if not doctor.is_excluded(os.path.join(dirpath, d), self.p["exclude"]))
                for n in sorted(names):
                    if os.path.splitext(n)[1].lower().lstrip(".") in self.exts:
                        path = os.path.join(dirpath, n)
                        if not doctor.is_excluded(path, self.p["exclude"]):
                            yield path

    def due(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        row = self.state.file_row(path)
        if not row:
            return st
        size, mtime, status, checked_at = row[0], row[1], row[2], row[3]
        if size != st.st_size or mtime != int(st.st_mtime):
            return st
        if status == "error" and time.time() - (checked_at or 0) > 86400:
            return st
        queued_at = row[5]
        if (status == "damaged" and queued_at and (checked_at or 0) < queued_at
                and time.time() - queued_at > self.retry_after and not self._unmanic_busy(path)):
            if self._requeue_repair(path, queued_at):
                return None
            return st  # Media Doctor had its turn and left the file as it was: look again
        if time.time() - (checked_at or 0) > self.p["recheck_days"] * 86400:
            return st
        return None

    def _requeue_repair(self, path, queued_at):
        """The repair never ran (Unmanic dropped its queue on a restart) or
        failed (stopped, out of memory): queue it again instead of judging
        the file. Up to `repair_retries` times, then the file is checked as
        it is and goes on to a redownload if still damaged."""
        try:
            result = self.unmanic.last_task(path, queued_at)
        except Exception:
            return True   # cannot tell yet: ask again next pass
        if result is True:
            return False
        tries = (self.state.q("SELECT repair_tries FROM files WHERE path=?", (path,), one=True) or [0])[0] or 0
        if tries >= int(self.p.get("repair_retries", 2)):
            return False
        why = "never ran" if result is None else "failed"
        self.state.q("UPDATE files SET queued_at=NULL, repair_tries=? WHERE path=?", (tries + 1, path))
        self.state.event("queue", "repair %s, queuing again (try %d): %s" % (why, tries + 2, path))
        log.info("repair of %s %s, queuing it again", path, why)
        return True

    def _unmanic_busy(self, path):
        try:
            return self.unmanic.busy_with(path)
        except Exception:
            return True

    # one file --------------------------------------------------------------
    def check(self, path, st):
        while not self.gate() and not self.stop:
            self.progress["skipped_busy"] += 1
            time.sleep(15)
        if self.stop:
            return
        self.progress["current"].append(path)
        try:
            info, check, findings = doctor.examine(path, self.cfg)
            status = classify_findings(findings)
            serious = [f for f in findings if f["kind"] in SERIOUS or f["kind"] == "no_audio"]
            self.state.record_file(path, st.st_size, int(st.st_mtime), status, summarize(serious))
            self.state.set_codec(path, video_codec(info.get("streams")))
            self.note_tracks(path, info.get("streams"), (info.get("format") or {}).get("duration"))
            self.progress["checked"] += 1
            if status == "damaged":
                before = self.state.file_row(path)
                queued = before[5] if before else None
                # a mark from long ago, or from before the file was replaced, says
                # nothing about this file: it gets its own repair first
                tried = bool(queued) and repaired_this(st.st_mtime, queued)
                if queued and not tried:
                    self.state.q("UPDATE files SET queued_at=NULL, repair_tries=NULL WHERE path=?", (path,))
                log.info("damaged: %s (%s)", path, summarize(serious))
                detail = summarize(serious)
                if tried:
                    detail = "still damaged after Media Doctor tried to repair it, needs a redownload: " + detail
                self.state.upsert_finding("file:" + path, "scan", "needs_redownload" if tried else "damaged",
                                          "error", os.path.basename(path), detail, {"path": path})
                if tried:
                    self.replace(path, detail)
            elif status == "no_audio":
                self.state.upsert_finding("file:" + path, "scan", "no_audio", "warning",
                                          os.path.basename(path), "video with no audio track", {"path": path})
            else:
                self.state.q("UPDATE findings SET resolved_at=? WHERE key=? AND resolved_at IS NULL",
                             (time.time(), "file:" + path))
                self.state.q("UPDATE files SET repair_tries=NULL, queued_at=NULL WHERE path=?", (path,))
        except Exception as e:  # never let one file stop the pass
            log.warning("could not check %s: %s", path, e)
            self.state.record_file(path, st.st_size, int(st.st_mtime), "error", str(e))
        finally:
            self.progress["current"].remove(path)

    def note_codec(self, path):
        """Files checked before codecs/tracks were recorded: a header-only ffprobe fills them in."""
        try:
            p = subprocess.run([self.cfg["ffprobe"], "-v", "error", "-print_format", "json", "-show_streams",
                                "-show_format", path], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, errors="replace", timeout=120)
            data = json.loads(p.stdout or "{}")
            self.state.set_codec(path, video_codec(data.get("streams")))
            self.note_tracks(path, data.get("streams"), (data.get("format") or {}).get("duration"))
        except Exception as e:
            log.warning("could not read the codec of %s: %s", path, e)

    def note_tracks(self, path, streams, duration):
        """Dolby Vision flag, audio languages and English subtitles (see tracks.py)."""
        if not self.k.get("enabled") or not streams:
            return
        try:
            packets = self.count_packets(path, tracks.needs_counts(streams))
            dual = any(path.startswith(r.rstrip("/") + "/") for r in self.k.get("dual_roots", []))
            summary, problems = tracks.inspect(path, streams, duration, packets, dual)
        except Exception as e:
            log.warning("could not read the tracks of %s: %s", path, e)
            return
        self.state.set_tracks(path, summary)
        key = "tracks:" + path
        wanted = set(self.k.get("checks", []))
        problems = [(k, d) for k, d in problems if k in wanted]
        if problems:
            kinds = ", ".join(k for k, _ in problems)
            self.state.upsert_finding(key, "tracks", problems[0][0], "warning", os.path.basename(path),
                                      "; ".join("%s: %s" % kd for kd in problems),
                                      {"path": path, "kinds": kinds, **summary})
        else:
            self.state.q("UPDATE findings SET resolved_at=? WHERE key=? AND resolved_at IS NULL",
                         (time.time(), key))

    def count_packets(self, path, indexes):
        """Subtitle packets (= lines) of the given streams. Reads the whole
        file, so it only runs for English tracks flagged forced."""
        if not indexes:
            return {}
        try:
            p = subprocess.run([self.cfg["ffprobe"], "-v", "error", "-select_streams", "s", "-count_packets",
                                "-show_entries", "stream=index,nb_read_packets", "-of", "json", path],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                               timeout=600)
            return {st["index"]: int(st.get("nb_read_packets") or 0)
                    for st in json.loads(p.stdout or "{}").get("streams", []) if st.get("index") in indexes}
        except Exception as e:
            log.warning("could not count subtitle lines of %s: %s", path, e)
            return {}

    def tracks_due(self, path):
        """No track info yet, or an open track finding not looked at for a day
        (Bazarr may have fetched a better subtitle, or the file was replaced)."""
        if not self.k.get("enabled"):
            return False
        at = self.state.tracks_at(path)
        if at is None:
            return True
        return path in self._open_tracks and time.time() - at > 86400

    def replace(self, path, detail):
        """Still broken after a repair: have Sonarr/Radarr delete it and search again."""
        if not (self.redl and self.redl.enabled()):
            return
        if self.redl.budget() <= 0:
            log.info("redownload limit for today reached, keeping %s for later", path)
            return
        # a quick check looks at a few pieces; decode the whole file before deleting anything
        _, _, full = doctor.examine(path, dict(self.cfg, check="full"))
        serious = [f for f in full if f["kind"] in SERIOUS]
        if not serious:
            log.info("full decode found %s fine, not replacing it", path)
            self.state.q("UPDATE files SET status='clean', summary='' WHERE path=?", (path,))
            self.state.q("UPDATE findings SET resolved_at=? WHERE key=? AND resolved_at IS NULL",
                         (time.time(), "file:" + path))
            return
        detail = summarize(serious)
        if all(f["kind"] == "timestamps" for f in serious):
            log.info("%s only has bad timestamps and still plays, not deleting it", path)
            return
        try:
            note = self.redl.replace(path)
            self.state.upsert_finding("file:" + path, "scan", "redownloading", "warning",
                                      os.path.basename(path), note + " (was: " + detail + ")", {"path": path})
            self.state.q("UPDATE files SET status='replaced' WHERE path=?", (path,))
        except Exception as e:
            if type(e).__name__ == "Untracked":
                self.state.upsert_finding("file:" + path, "scan", "stray_damaged", "warning", os.path.basename(path),
                                          "%s, so it cannot be redownloaded; probably a leftover copy, "
                                          "safe to delete if the app has this episode/movie: %s" % (e, detail),
                                          {"path": path})
            log.warning("could not replace %s: %s", path, e)

    # sending work to Unmanic ----------------------------------------------
    def feed_unmanic(self):
        """Queue damaged files (then deep checks) while the repair queue has room."""
        lib = self.u["repair_library_id"]
        try:
            room = self.u["max_pending_repairs"] - self.unmanic.pending_count(lib)
        except Exception as e:
            log.warning("Unmanic unreachable: %s", e)
            return
        if room <= 0 or not self.gate():
            return
        # a damaged file goes to Media Doctor once; if it is still damaged when
        # checked again, the finding says it needs a redownload instead
        # records of files that are gone must not fill the limit, so filter before cutting to size
        todo = self.existing(
            "SELECT path FROM files WHERE status='damaged' AND queued_at IS NULL ORDER BY checked_at", room)
        if len(todo) < room and self.deep_budget() > 0:
            n = min(room - len(todo), self.deep_budget())
            todo += self.existing(
                "SELECT path FROM files WHERE status='clean' ORDER BY COALESCE(deep_at,0), checked_at", n)
        for path in todo:
            try:
                self.unmanic.queue(path, lib)
                row = self.state.file_row(path)
                self.state.mark(path, "queued_at" if row and row[2] == "damaged" else "deep_at")
                self.state.event("queue", "sent to Unmanic: " + path)
                log.info("queued for Media Doctor: %s", path)
            except Exception as e:
                # "already exists" is fine; anything else is logged
                if "already exists" not in str(e):
                    log.warning("could not queue %s: %s", path, e)

    def existing(self, sql, n):
        """The first n paths from the query that are still on disk."""
        out = []
        for (path,) in self.state.q(sql):
            if len(out) >= n:
                break
            if os.path.exists(path):
                out.append(path)
        return out

    def transcode_library(self, path):
        for root, lib in self.t_libs:
            if path.startswith(root):
                return lib
        return None

    def feed_transcode(self):
        """Hand files in an old codec (h264) to their own Unmanic library, which re-encodes them to HEVC."""
        if not (self.t.get("enabled") and self.t_codecs and self.t_libs) or not self.gate():
            return
        try:
            waiting = sum(self.unmanic.pending_count(lib) for lib in {l for _, l in self.t_libs})
        except Exception as e:
            log.warning("Unmanic unreachable: %s", e)
            return
        day = time.time() - 86400
        sent_today = self.state.q("SELECT COUNT(*) FROM files WHERE transcode_at > ?", (day,), one=True)[0]
        room = min(int(self.t["max_pending"]) - waiting, int(self.t["max_per_day"]) - sent_today)
        if room <= 0:
            return
        retry = time.time() - float(self.t["retry_days"]) * 86400
        marks = ",".join("?" * len(self.t_codecs))
        dv = " OR dv=1" if self.t.get("dolby_vision") else ""  # Dolby Vision goes to HEVC without DV
        rows = self.state.q(
            "SELECT path FROM files WHERE status IN ('clean','no_audio') AND (lower(vcodec) IN (%s)%s) "
            "AND COALESCE(transcode_at,0) < ? ORDER BY COALESCE(transcode_at,0), size DESC" % (marks, dv),
            (*self.t_codecs, retry))
        sent = 0
        for (path,) in rows:
            if sent >= room:
                break
            lib = self.transcode_library(path)
            if lib is None:
                continue
            if not os.path.exists(path):
                # move a gone file to the back of the line; older than a day so it is not counted as sent.
                # If the whole library folder is missing (a mount is down), leave the records alone
                if any(path.startswith(r) and os.path.isdir(r) for r, _ in self.t_libs):
                    self.state.q("UPDATE files SET transcode_at=? WHERE path=?", (day - 1, path))
                continue
            try:
                self.unmanic.queue(path, lib)
            except Exception as e:
                if "already exists" not in str(e):
                    log.warning("could not queue %s for transcoding: %s", path, e)
                    continue
            self.state.q("UPDATE files SET transcode_at=? WHERE path=?", (time.time(), path))
            self.state.event("transcode", "sent to Unmanic for HEVC: " + path)
            log.info("queued for HEVC (library %s): %s", lib, path)
            sent += 1

    def deep_budget(self):
        day = time.time() - 86400
        done = self.state.q("SELECT COUNT(*) FROM files WHERE deep_at > ?", (day,), one=True)[0]
        return max(0, int(self.p["deep_checks_per_day"]) - done)

    # main loop -------------------------------------------------------------
    def run(self):
        time.sleep(self.p["start_delay_seconds"])
        pool = ThreadPoolExecutor(max(1, int(self.p["threads"])), thread_name_prefix="scan")
        while not self.stop:
            self.progress.update(pass_started=time.time(), seen=0, checked=0)
            self._open_tracks = {r[0][len("tracks:"):] for r in self.state.q(
                "SELECT key FROM findings WHERE source='tracks' AND resolved_at IS NULL")}
            futures = []
            for path in self.files():
                if self.stop:
                    break
                self.progress["seen"] += 1
                st = self.due(path)
                if st is not None:
                    futures.append(pool.submit(self.check, path, st))
                elif (self.t.get("enabled") and self.state.codec_of(path) is None) or self.tracks_due(path):
                    futures.append(pool.submit(self.note_codec, path))
                if len(futures) >= 50:
                    for f in futures:
                        f.result()
                    futures = []
                    self.feed_unmanic()
                    self.feed_transcode()
            for f in futures:
                f.result()
            self.feed_unmanic()
            self.feed_transcode()
            log.info("scan pass done: %d files seen, %d checked", self.progress["seen"], self.progress["checked"])
            self.state.event("scan", "pass done: %d files, %d checked" % (self.progress["seen"], self.progress["checked"]))
            # between passes keep feeding Unmanic, then look for new files every 30 minutes
            for _ in range(60):
                if self.stop:
                    break
                time.sleep(30)
                self.feed_unmanic()
                self.feed_transcode()
