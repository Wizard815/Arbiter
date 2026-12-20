"""Fast lane: what someone just asked for in Seerr downloads first.

Sonarr/Radarr send a Grab webhook with the SABnzbd job id. If the series or
movie has a Seerr request from the last `window_hours`, the job is set to
High priority and moved to the top of SABnzbd's queue, ahead of backlog
searches and upgrades.

First episodes: when a requested series is added and no season pack fits,
Sonarr searches every episode in turn and grabs only after the whole season
(62 episodes took about 20 minutes). On SeriesAdd the fast lane also asks for
the first `first_episodes` missing episodes on their own, which Sonarr runs
next to its big search, so the download starts within a minute or two.
"""
import logging
import time

log = logging.getLogger("arbiter.fastlane")


def _ts(iso):
    try:
        return time.mktime(time.strptime((iso or "")[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except ValueError:
        return 0.0


def requested(reqs, app, item, since):
    """Is there a Seerr request for this Sonarr series / Radarr movie since `since`?

    `item` is the webhook's series/movie (or a bare Sonarr/Radarr id). Seerr
    stores the Sonarr/Radarr id only once the add returns, which can be after
    the webhook, so the TVDB/TMDB id counts too."""
    if not isinstance(item, dict):
        item = {"id": item}
    kind = "tv" if app == "sonarr" else "movie"
    ext_key, ext_val = ("tvdbId", item.get("tvdbId")) if app == "sonarr" else ("tmdbId", item.get("tmdbId"))
    for r in reqs:
        m = r.get("media") or {}
        if r.get("type") != kind or _ts(r.get("createdAt")) < since:
            continue
        if item.get("id") in (m.get("externalServiceId"), m.get("externalServiceId4k")):
            return True
        if ext_val and m.get(ext_key) == ext_val:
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

    def recent_requests(self, fresh=False):
        at, reqs = self._cache
        if fresh or time.time() - at > 30:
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
        if not requested(self.recent_requests(), app, item, since):
            return False
        self.apps["sabnzbd"].bump(nzo)
        title = (body.get("release") or {}).get("releaseTitle") or item.get("title")
        self.state.event("fastlane", "%s request: %s moved to the top of SABnzbd" % (app, title))
        log.info("fast lane: %s %s", app, title)
        return True

    def first_episodes(self, series, wait_seconds=90):
        """SeriesAdd: search the first few missing episodes right away."""
        if not isinstance(series, dict):
            series = {"id": series}
        series_id = series["id"]
        n = int(self.conf.get("first_episodes", 3))
        sonarr = self.apps.get("sonarr")
        if not self.enabled() or n <= 0 or not sonarr:
            return None
        since = time.time() - float(self.conf.get("window_hours", 48)) * 3600
        if not requested(self.recent_requests(fresh=True), "sonarr", series, since):
            return False
        eps, deadline = [], time.time() + wait_seconds
        while time.time() < deadline:          # episodes appear once Sonarr's refresh is done
            eps = sonarr.get("/episode?seriesId=%d" % series_id)
            if eps:
                break
            time.sleep(5)
        now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        want = sorted((e for e in eps if e.get("monitored") and not e.get("hasFile") and e.get("seasonNumber", 0) > 0
                       and (e.get("airDateUtc") or "9") < now),
                      key=lambda e: (e["seasonNumber"], e["episodeNumber"]))[:n]
        if not want:
            return False
        sonarr.post("/command", {"name": "EpisodeSearch", "episodeIds": [e["id"] for e in want]})
        self.state.event("fastlane", "sonarr series %d: searching first %d episode(s) now" % (series_id, len(want)))
        log.info("fast lane: first %d episodes of series %d", len(want), series_id)
        return [e["id"] for e in want]
