"""The profile: one TOML file that says what Arbiter watches and its limits."""
import copy
import tomllib

DEFAULTS = {
    "name": "default",
    "unmanic": {
        "url": "http://unmanic:8888",
        "repair_library_id": 7,
        "worker_group_id": 1,
        "max_pending_repairs": 4,
    },
    "limits": {
        "max_workers": 4,
        "cpu_percent": 60,
        "gpu_percent": 60,
        "vram_percent": 50,
        "gpu_index": 0,
        "interval_seconds": 10,
        "calm_margin": 10,
        "calm_seconds": 60,
        "over_grace_seconds": 30,
        "vram_terminate_after_seconds": 180,
    },
    "scan": {
        "enabled": True,
        "roots": [],
        "exclude": ["_original", "_broken"],
        "extensions": "mkv,mp4,m4v,avi,mov,ts,m2ts,mts,wmv,webm,mpg,mpeg,flv,divx,ogm",
        "threads": 2,
        "decode_threads": 4,
        "recheck_days": 90,
        "deep_checks_per_day": 20,
        "start_delay_seconds": 30,
        "recheck_after_repair_hours": 2,
        "repair_retries": 2,      # a repair that never ran or failed is queued again this often
    },
    "transcode": {
        "enabled": False,
        "codecs": ["h264"],       # video codecs handed to Unmanic to become HEVC
        "max_pending": 4,         # transcode jobs waiting in Unmanic at once
        "max_per_day": 40,
        "retry_days": 7,          # still this codec this long after being sent: send again
        "libraries": {},          # library root -> Unmanic library id
        "dolby_vision": False,    # also send Dolby Vision files (any codec) to become plain HEVC
    },
    "tracks": {
        "enabled": False,         # read DV, audio languages and English subtitles of every file
        "dual_roots": ["/library/anime-show", "/library/anime-movie"],  # fake-dual check only here
        "checks": ["dolby_vision", "fake_dual", "forced_only_subs", "sub_wrongly_forced", "sub_looks_forced"],
    },
    "redownload": {
        "enabled": False,
        "max_per_day": 10,
        "keep_root": "/second-recycle",  # the old file is copied here first (compose.dualaudio.yaml mounts it)
    },
    "audit": {
        "enabled": True,
        "interval_hours": 6,
        "action": "report",
        "max_moves_per_run": 2,
        "runtime_min_ratio": 0.5,
        "stuck_request_hours": 6,
        "roots": {"sonarr": {}, "radarr": {}},
        "tags": {"sonarr": {}, "radarr": {}},
        "overrides": {},
        "profiles": {"sonarr": {}, "radarr": {}},   # class -> quality profile name, set when a title is moved
        "hook": True,                               # POST /hook/<app> from Sonarr/Radarr checks a new title at once
    },
    "fastlane": {"enabled": True, "window_hours": 48, "first_episodes": 3},
    "sabclean": {"enabled": False, "roots": [], "min_age_hours": 24, "interval_hours": 24},
    "dualaudio": {
        "enabled": False,
        "mode": "report",              # report | preview (search, grab nothing) | fetch
        "interval_minutes": 30,
        "second_copies": True,         # no dual audio: keep a second file with the missing language
        "second_root": "/second",      # holds shows/ and movies/, added to Plex's anime libraries
        "recycle_root": "/second-recycle",
        "recycle_days": 14,            # replaced second copies are kept this long
        "sab_done": "/sab-done",       # SABnzbd's completed folder
        # Sonarr/Radarr's anime folder -> the same folder, writable, here: an old file
        # is put back there if a "dual audio" release turns out not to be
        "write_roots": {"/media/Anime-Show": "/restore/anime-show", "/media/Anime-Movie": "/restore/anime-movie"},
        "category": "arbiter-anime",   # SABnzbd category Sonarr/Radarr do not watch
        "max_active": 3,               # downloads started by Arbiter at once
        "grabs_per_day": 20,
        "searches_per_run": 5,
        "searches_per_day": 40,        # each one asks every indexer
        "season_search": False,        # season packs. Off: for anime Sonarr asks every indexer once per
                                       # episode, which took over 10 minutes and hundreds of requests
        "season_search_from": 3,       # with it on: gaps in a season before one season search
        "recheck_days": 14,            # nothing found: look again after this
        "new_days": 90,                # aired this recently, dubs are still coming:
        "new_recheck_days": 3,
        "job_timeout_hours": 48,
        "retry_hours": 6,              # a grab that failed: try that episode again after this
        "max_resolution": 1080,
        "min_size_ratio": 0.5,         # a dual release under half the old file's size per episode is passed over (0 = off)
        "max_second_gb_per_episode": 4,
        "max_second_total_gb": 500,
        "min_free_gb": 200,            # never download below this much free space
        "specials": False,             # season 0
        "only": [],                    # search only these: "Title" or "Title S01E03"
        "blocked_formats": ["Anime Raws", "Anime LQ Groups", "AV1", "VOSTFR", "Not Japanese/English"],
        "uid": 99,
        "gid": 100,
    },
    "apps": {},
    "web": {"port": 8095},
    "data_dir": "/config",
}


def _merge(base, extra):
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path):
    with open(path, "rb") as f:
        user = tomllib.load(f)
    prof = _merge(copy.deepcopy(DEFAULTS), user)
    lim = prof["limits"]
    lim["max_workers"] = max(0, min(int(lim["max_workers"]), 12))  # Unmanic supports 12
    if prof["audit"]["action"] not in ("report", "fix"):
        raise ValueError("audit.action must be 'report' or 'fix'")
    if prof["dualaudio"]["mode"] not in ("report", "preview", "fetch"):
        raise ValueError("dualaudio.mode must be 'report', 'preview' or 'fetch'")
    return prof
