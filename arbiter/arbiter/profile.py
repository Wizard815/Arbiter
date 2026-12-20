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
    return prof
