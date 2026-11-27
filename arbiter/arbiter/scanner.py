"""Walks the library, quick-checks each file with Media Doctor's checks and
sends damaged files to Unmanic's repair library.

Every file is checked once, then again after `recheck_days` or when its
size or modified time changes. Each day `deep_checks_per_day` healthy files
(the ones fully checked longest ago) are also sent to Unmanic, where Media
Doctor decodes them end to end, so over time the whole library gets a full
check without ever swamping the server."""
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

import doctor  # media_doctor/lib/doctor.py, copied into the image

log = logging.getLogger("arbiter.scan")

SERIOUS = set(doctor.SERIOUS) | {"index", "unreadable"}


def summarize(findings):
    parts = []
    for f in findings:
        where = "stream %s" % f["stream"] if f.get("stream") is not None else "container"
        parts.append("%s in %s x%d" % (f["kind"], where, f["count"]))
    return ", ".join(parts)


def classify_findings(findings):
    kinds = {f["kind"] for f in findings}
    if kinds & SERIOUS:
        return "damaged"
    if "no_audio" in kinds:
        return "no_audio"
    return "clean"


class Scanner:
    def __init__(self, prof, state, unmanic, gate):
        self.p = prof["scan"]
        self.u = prof["unmanic"]
        self.state = state
        self.unmanic = unmanic
        self.gate = gate          # callable -> True when the governor allows work
        self.exts = {e.strip().lower().lstrip(".") for e in self.p["extensions"].split(",") if e.strip()}
        self.cfg = dict(doctor.DEFAULTS, check="quick", fix=False,
                        decode_threads=int(self.p.get("decode_threads", 4)))  # keep each check light
        self.progress = {"pass_started": None, "seen": 0, "checked": 0, "skipped_busy": 0, "current": []}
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
        if time.time() - (checked_at or 0) > self.p["recheck_days"] * 86400:
            return st
        return None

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
            self.progress["checked"] += 1
            if status == "damaged":
                before = self.state.file_row(path)
                tried = bool(before and before[5])
                log.info("damaged: %s (%s)", path, summarize(serious))
                detail = summarize(serious)
                if tried:
                    detail = "still damaged after Media Doctor tried to repair it, needs a redownload: " + detail
                self.state.upsert_finding("file:" + path, "scan", "needs_redownload" if tried else "damaged",
                                          "error", os.path.basename(path), detail, {"path": path})
            elif status == "no_audio":
                self.state.upsert_finding("file:" + path, "scan", "no_audio", "warning",
                                          os.path.basename(path), "video with no audio track", {"path": path})
            else:
                self.state.q("UPDATE findings SET resolved_at=? WHERE key=? AND resolved_at IS NULL",
                             (time.time(), "file:" + path))
        except Exception as e:  # never let one file stop the pass
            log.warning("could not check %s: %s", path, e)
            self.state.record_file(path, st.st_size, int(st.st_mtime), "error", str(e))
        finally:
            self.progress["current"].remove(path)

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
        todo = [r[0] for r in self.state.q(
            "SELECT path FROM files WHERE status='damaged' AND queued_at IS NULL "
            "ORDER BY checked_at LIMIT ?", (room,))]
        if len(todo) < room and self.deep_budget() > 0:
            n = min(room - len(todo), self.deep_budget())
            todo += [r[0] for r in self.state.q(
                "SELECT path FROM files WHERE status='clean' ORDER BY COALESCE(deep_at,0), checked_at LIMIT ?", (n,))]
        for path in todo:
            if not os.path.exists(path):
                continue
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
            futures = []
            for path in self.files():
                if self.stop:
                    break
                self.progress["seen"] += 1
                st = self.due(path)
                if st is not None:
                    futures.append(pool.submit(self.check, path, st))
                if len(futures) >= 50:
                    for f in futures:
                        f.result()
                    futures = []
                    self.feed_unmanic()
            for f in futures:
                f.result()
            self.feed_unmanic()
            log.info("scan pass done: %d files seen, %d checked", self.progress["seen"], self.progress["checked"])
            self.state.event("scan", "pass done: %d files, %d checked" % (self.progress["seen"], self.progress["checked"]))
            # between passes keep feeding Unmanic, then look for new files every 30 minutes
            for _ in range(60):
                if self.stop:
                    break
                time.sleep(30)
                self.feed_unmanic()
