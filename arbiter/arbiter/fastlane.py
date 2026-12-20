"""Fast lane: what someone just asked for in Seerr downloads first.

Sonarr/Radarr send a Grab webhook with the SABnzbd job id. If the series or
movie has a Seerr request from the last `window_hours`, the job is set to
High priority and moved to the top of SABnzbd's queue, ahead of backlog
searches and upgrades.
"""
import logging
import time

log = logging.getLogger("arbiter.fastlane")


def _ts(iso):
    try:
        return time.mktime(time.strptime((iso or "")[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except ValueError:
        return 0.0


def requested(reqs, app, item_id, since):
    """Is there a Seerr request for this Sonarr series / Radarr movie since `since`?"""
    kind = "tv" if app == "sonarr" else "movie"
    for r in reqs:
        m = r.get("media") or {}
        if r.get("type") != kind or _ts(r.get("createdAt")) < since:
            continue
        if item_id in (m.get("externalServiceId"), m.get("externalServiceId4k")):
            return True
    return False


class FastLane:
    def __init__(self, conf, apps, state):
        self.conf = conf
        self.apps = apps
        self.state = state
        self._cache = (0.0, [])

    def enabled(self):
        return self.conf.get("enabled", True) and "sabnzbd" in self.apps and "seerr" in self.apps

    def recent_requests(self):
        at, reqs = self._cache
        if time.time() - at > 30:
            reqs = self.apps["seerr"].get("/request?take=100&skip=0&sort=added&filter=all").get("results", [])
            self._cache = (time.time(), reqs)
        return reqs

    def on_grab(self, app, body):
        if not self.enabled():
            return None
        item = body.get("series") if app == "sonarr" else body.get("movie")
        nzo = body.get("downloadId") or ""
        client = (body.get("downloadClientType") or body.get("downloadClient") or "").lower()
        if not item or not nzo.startswith("SABnzbd_nzo_") or (client and "sab" not in client):
            return None
        since = time.time() - float(self.conf.get("window_hours", 48)) * 3600
        if not requested(self.recent_requests(), app, item.get("id"), since):
            return False
        self.apps["sabnzbd"].bump(nzo)
        title = (body.get("release") or {}).get("releaseTitle") or item.get("title")
        self.state.event("fastlane", "%s request: %s moved to the top of SABnzbd" % (app, title))
        log.info("fast lane: %s %s", app, title)
        return True
