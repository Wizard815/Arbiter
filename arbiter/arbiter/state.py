"""Arbiter's memory: one SQLite file in the data directory."""
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER,
  status TEXT, summary TEXT, checked_at REAL, deep_at REAL, queued_at REAL);
CREATE INDEX IF NOT EXISTS files_status ON files(status);
CREATE TABLE IF NOT EXISTS findings (
  key TEXT PRIMARY KEY, source TEXT, kind TEXT, severity TEXT, title TEXT,
  detail TEXT, data TEXT, first_seen REAL, last_seen REAL, resolved_at REAL);
CREATE TABLE IF NOT EXISTS requeue (path TEXT PRIMARY KEY, library_id INTEGER, added REAL);
CREATE TABLE IF NOT EXISTS events (ts REAL, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS gov_paused (worker_id TEXT PRIMARY KEY);
"""


class State:
    def __init__(self, data_dir):
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "arbiter.db")
        self.lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)
            have = {r[1] for r in c.execute("PRAGMA table_info(files)")}
            for col, typ in (("vcodec", "TEXT"), ("transcode_at", "REAL"), ("dv", "INTEGER"),
                             ("tracks", "TEXT"), ("tracks_at", "REAL"), ("repair_tries", "INTEGER")):
                if col not in have:
                    c.execute("ALTER TABLE files ADD COLUMN %s %s" % (col, typ))

    def _conn(self):
        return sqlite3.connect(self.path, timeout=60)

    def q(self, sql, args=(), one=False):
        with self.lock:
            conn = self._conn()
            try:
                with conn:
                    cur = conn.execute(sql, args)
                    rows = cur.fetchall()
            finally:
                conn.close()
        return (rows[0] if rows else None) if one else rows

    # files -------------------------------------------------------------
    def file_row(self, path):
        return self.q("SELECT size, mtime, status, checked_at, deep_at, queued_at FROM files WHERE path=?", (path,), one=True)

    def record_file(self, path, size, mtime, status, summary):
        self.q("INSERT INTO files(path,size,mtime,status,summary,checked_at) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, status=excluded.status, "
               "summary=excluded.summary, checked_at=excluded.checked_at",
               (path, size, mtime, status, summary[:500], time.time()))

    def mark(self, path, field):
        assert field in ("deep_at", "queued_at")
        self.q("UPDATE files SET %s=? WHERE path=?" % field, (time.time(), path))

    def set_codec(self, path, codec):
        self.q("UPDATE files SET vcodec=? WHERE path=?", (codec or "none", path))

    def codec_of(self, path):
        r = self.q("SELECT vcodec FROM files WHERE path=?", (path,), one=True)
        return r[0] if r else None

    def set_tracks(self, path, summary):
        self.q("UPDATE files SET dv=?, tracks=?, tracks_at=? WHERE path=?",
               (1 if summary.get("dv") else 0, json.dumps(summary), time.time(), path))

    def tracks_at(self, path):
        r = self.q("SELECT tracks_at FROM files WHERE path=?", (path,), one=True)
        return r[0] if r else None

    def counts(self):
        return dict(self.q("SELECT status, COUNT(*) FROM files GROUP BY status"))

    # findings ----------------------------------------------------------
    def upsert_finding(self, key, source, kind, severity, title, detail, data=None):
        now = time.time()
        self.q("INSERT INTO findings(key,source,kind,severity,title,detail,data,first_seen,last_seen,resolved_at) "
               "VALUES(?,?,?,?,?,?,?,?,?,NULL) ON CONFLICT(key) DO UPDATE SET severity=excluded.severity, "
               "title=excluded.title, detail=excluded.detail, data=excluded.data, last_seen=excluded.last_seen, "
               "resolved_at=NULL", (key, source, kind, severity, title, detail, json.dumps(data or {}), now, now))

    def resolve_missing(self, source, seen_keys):
        """Findings of `source` not seen in this run are marked resolved."""
        rows = self.q("SELECT key FROM findings WHERE source=? AND resolved_at IS NULL", (source,))
        gone = [r[0] for r in rows if r[0] not in seen_keys]
        now = time.time()
        for k in gone:
            self.q("UPDATE findings SET resolved_at=? WHERE key=?", (now, k))
        return len(gone)

    def open_findings(self, limit=500):
        rows = self.q("SELECT key,source,kind,severity,title,detail,data,first_seen,last_seen FROM findings "
                      "WHERE resolved_at IS NULL ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 "
                      "ELSE 2 END, source, title LIMIT ?", (limit,))
        keys = ("key", "source", "kind", "severity", "title", "detail", "data", "first_seen", "last_seen")
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            d["data"] = json.loads(d["data"] or "{}")
            out.append(d)
        return out

    # re-queue after a terminate -----------------------------------------
    def add_requeue(self, path, library_id):
        self.q("INSERT OR REPLACE INTO requeue VALUES(?,?,?)", (path, library_id, time.time()))

    def take_requeue(self):
        rows = self.q("SELECT path, library_id FROM requeue")
        return rows

    def drop_requeue(self, path):
        self.q("DELETE FROM requeue WHERE path=?", (path,))

    # workers the governor paused (kept across restarts) -----------------
    def gov_paused(self):
        return {r[0] for r in self.q("SELECT worker_id FROM gov_paused")}

    def set_gov_paused(self, ids):
        with self.lock:
            conn = self._conn()
            try:
                with conn:
                    conn.execute("DELETE FROM gov_paused")
                    conn.executemany("INSERT INTO gov_paused VALUES(?)", [(i,) for i in sorted(ids)])
            finally:
                conn.close()

    # events ------------------------------------------------------------
    def event(self, kind, text):
        self.q("INSERT INTO events VALUES(?,?,?)", (time.time(), kind, text[:500]))
        self.q("DELETE FROM events WHERE ts < ?", (time.time() - 14 * 86400,))

    def recent_events(self, n=50):
        return [{"ts": t, "kind": k, "text": x} for t, k, x in
                self.q("SELECT ts, kind, text FROM events ORDER BY ts DESC LIMIT ?", (n,))]
