"""Small JSON clients for Unmanic, the *arr apps and Seerr (standard library only)."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import VERSION


class ApiError(Exception):
    pass


def _call(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Accept": "application/json"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise ApiError("%s %s -> HTTP %s: %s" % (method, url.split("?")[0], e.code, e.read()[:300])) from None
    except (urllib.error.URLError, OSError) as e:
        raise ApiError("%s %s -> %s" % (method, url.split("?")[0], e)) from None
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {"raw": raw[:300].decode(errors="replace")}


def fetch(url, timeout=120, limit=50 << 20):
    """A file's bytes (an NZB). The URL can carry a key, so it never reaches the error."""
    try:
        # indexers answer 403 to Python's default client name
        req = urllib.request.Request(url, headers={"User-Agent": "Arbiter/%s" % VERSION})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(limit + 1)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ApiError("download from %s failed: %s" % (url.split("?")[0], getattr(e, "reason", e))) from None
    if len(raw) > limit or b"<nzb" not in raw[:4096]:
        raise ApiError("download from %s is not an NZB" % url.split("?")[0])
    return raw


def read_key(path):
    """API key from an *arr config.xml or Seerr's settings.json."""
    with open(path) as f:
        text = f.read()
    if path.endswith(".json"):
        return json.loads(text)["main"]["apiKey"]
    if path.endswith(".ini"):          # SABnzbd
        m = re.search(r"^api_key\s*=\s*(\S+)", text, re.M)
        if not m:
            raise ValueError("no api_key in %s" % path)
        return m.group(1)
    m = re.search(r"<ApiKey>([^<]+)</ApiKey>", text)
    if not m:
        raise ValueError("no <ApiKey> in %s" % path)
    return m.group(1)


class Unmanic:
    def __init__(self, url):
        self.base = url.rstrip("/") + "/unmanic/api/v2"

    def get(self, path):
        return _call("GET", self.base + path)

    def post(self, path, body=None):
        return _call("POST", self.base + path, body if body is not None else {})

    def delete(self, path, body=None):
        return _call("DELETE", self.base + path, body if body is not None else {})

    def workers(self):
        return self.get("/workers/status").get("workers_status", [])

    def worker_group(self, gid):
        return self.post("/settings/worker_group/read", {"id": gid})

    def set_worker_count(self, gid, n):
        g = self.worker_group(gid)
        g = {k: g[k] for k in ("id", "locked", "name", "number_of_workers", "worker_event_schedules", "tags")}
        g["number_of_workers"] = int(n)
        return self.post("/settings/worker_group/write", g)

    def pause(self, wid):
        return self.post("/workers/worker/pause", {"worker_id": wid})

    def resume(self, wid):
        return self.post("/workers/worker/resume", {"worker_id": wid})

    def terminate(self, wid):
        # Unmanic only accepts DELETE here; a POST gets HTTP 405
        return self.delete("/workers/worker/terminate", {"worker_id": wid})

    def libraries(self):
        return self.get("/settings/libraries").get("libraries", [])

    def pending_count(self, library_id=None):
        body = {"start": 0, "length": 1}
        if library_id is not None:
            body["library_ids"] = [library_id]
        r = self.post("/pending/tasks", body)
        return int(r.get("recordsFiltered", r.get("recordsTotal", 0)))

    def busy_with(self, path):
        """True while Unmanic still has this file waiting or in a worker."""
        import os
        name = os.path.basename(path)
        if any(w.get("current_file") == name for w in self.workers()):
            return True
        r = self.post("/pending/tasks", {"start": 0, "length": 50, "search_value": name})
        return any(t.get("abspath") == path or os.path.basename(t.get("abspath", "")) == name
                   for t in r.get("results", []))

    def last_task(self, path, since):
        """Unmanic's newest finished task for this file since `since`:
        True (worked), False (failed) or None (no such task: it was dropped)."""
        import os
        name = os.path.basename(path)
        r = self.post("/history/tasks", {"start": 0, "length": 20, "search_value": name})
        done = [t for t in r.get("results", [])
                if t.get("task_label") == name and (t.get("finish_time") or 0) >= since]
        if not done:
            return None
        return bool(max(done, key=lambda t: t["finish_time"]).get("task_success"))

    def queue(self, path, library_id):
        return self.post("/pending/create", {"path": path, "library_id": library_id})


class Arr:
    """Sonarr (v3 API), Radarr (v3) or Readarr (v1)."""

    def __init__(self, kind, url, key):
        self.kind = kind
        ver = "v1" if kind in ("readarr", "prowlarr") else "v3"
        self.base = "%s/api/%s" % (url.rstrip("/"), ver)
        self.h = {"X-Api-Key": key}

    def get(self, path):
        return _call("GET", self.base + path, headers=self.h, timeout=120)

    def put(self, path, body):
        return _call("PUT", self.base + path, body, headers=self.h, timeout=120)

    def post(self, path, body):
        return _call("POST", self.base + path, body, headers=self.h, timeout=120)

    def delete(self, path):
        return _call("DELETE", self.base + path, headers=self.h, timeout=120)

    def search(self, path):
        """Interactive search: asks every indexer and only lists; nothing is grabbed."""
        return _call("GET", self.base + path, headers=self.h, timeout=600)

    def parse(self, title):
        return self.get("/parse?" + urllib.parse.urlencode({"title": title}))


class Seerr:
    def __init__(self, url, key):
        self.base = url.rstrip("/") + "/api/v1"
        self.h = {"X-Api-Key": key}

    def get(self, path):
        return _call("GET", self.base + path, headers=self.h)


class Sabnzbd:
    def __init__(self, url, key):
        self.base = url.rstrip("/") + "/api"
        self.key = key

    def api(self, **params):
        params.update(output="json", apikey=self.key)
        return _call("GET", self.base + "?" + urllib.parse.urlencode(params))

    def add_nzb(self, data, name, category):
        """Upload an NZB; -> its job id."""
        boundary = uuid.uuid4().hex
        fields = {"mode": "addfile", "output": "json", "apikey": self.key, "cat": category, "nzbname": name}
        body = b"".join(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v))
                        .encode() for k, v in fields.items())
        body += ("--%s\r\nContent-Disposition: form-data; name=\"name\"; filename=\"%s.nzb\"\r\n"
                 "Content-Type: application/x-nzb\r\n\r\n" % (boundary, name)).encode()
        body += data + ("\r\n--%s--\r\n" % boundary).encode()
        req = urllib.request.Request(self.base, data=body, method="POST",
                                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                reply = json.loads(r.read())
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ApiError("SABnzbd addfile failed: %s" % e) from None
        if not reply.get("status") or not reply.get("nzo_ids"):
            raise ApiError("SABnzbd did not take the NZB: %s" % reply.get("error", reply))
        return reply["nzo_ids"][0]

    def bump(self, nzo_id):
        """High priority and the top of the queue."""
        self.api(mode="queue", name="priority", value=nzo_id, value2=1)
        self.api(mode="switch", value=nzo_id, value2=0)
