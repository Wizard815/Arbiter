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
    return prof
