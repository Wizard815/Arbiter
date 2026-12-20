#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Media Doctor for Unmanic.

  library scan  (on_library_management_file_test)
      ffprobe, and in "quick" mode a few short decodes, decide whether a file
      looks damaged. Damaged files (or, in "all" mode, every file not checked
      yet) are queued.
  worker        (on_worker_process)
      runs lib/doctor.py: a full decode "watch" of the file, then the gentlest
      fix that works (remux, new timestamps, dropping a broken stream,
      re-encoding only the damaged streams), checked again before it is kept.
  after a task  (on_postprocessor_task_results)
      remembers the result so unchanged files are not checked again, keeps a
      JSON report per file and a history log, and can send the result to
      Overseer.

The checking and fixing lives in lib/doctor.py, which also runs on its own.
"""

import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import urllib.request

from unmanic.libs.unplugins.settings import PluginSettings

try:
    from media_doctor.lib import doctor
except ImportError:  # loaded from somewhere other than Unmanic's plugin folder
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
    import doctor

logger = logging.getLogger("Unmanic.Plugin.media_doctor")
doctor.Log.quiet = True  # in-process checks log through `logger` instead

PLUGIN_ID = "media_doctor"
DOCTOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "doctor.py")


class Settings(PluginSettings):
    settings = {
        "library_screen":      "quick",
        "worker_check":        "full",
        "decode_hwaccel":      "cuda",
        "fix_mode":            "fix",
        "fail_unfixable":      True,
        "reencode_damaged":    True,
        "drop_broken_streams": True,
        "min_errors":          1,
        "video_encoder":       "match",
        "video_crf":           18,
        "video_preset":        "medium",
        "encode_hwaccel":      "nvenc",
        "audio_encoder":       "match",
        "output_container":    "keep",
        "extensions":          "mkv,mp4,m4v,avi,mov,ts,m2ts,mts,wmv,webm,mpg,mpeg,flv,divx,ogm",
        "exclude":             "_original, _broken",
        "ffmpeg":              "ffmpeg",
        "ffprobe":             "ffprobe",
        "overseer_url":        "",
        "overseer_token":      "",
    }

    def __init__(self, *args, **kwargs):
        super(Settings, self).__init__(*args, **kwargs)
        self.form_settings = {
            "library_screen": {
                "label":          "Library scan: how to spot damaged files",
                "description":    "Probe only is instant. Quick also decodes a few short pieces of each file "
                                  "(a few seconds per file). Queue every file sends each unchecked file to a "
                                  "worker for a full decode: thorough, but slow on a big library.",
                "input_type":     "select",
                "select_options": [
                    {"value": "probe", "label": "Probe only (ffprobe)"},
                    {"value": "quick", "label": "Quick (ffprobe + sample decode)"},
                    {"value": "all", "label": "Queue every unchecked file"},
                ],
            },
            "worker_check": {
                "label":          "Worker check",
                "description":    "Full decodes the whole file, like watching it at top speed.",
                "input_type":     "select",
                "select_options": [
                    {"value": "full", "label": "Full decode"},
                    {"value": "quick", "label": "Quick (sample decode)"},
                ],
            },
            "decode_hwaccel": {
                "label":          "Decode on",
                "description":    "NVIDIA GPU (NVDEC) is faster and leaves the CPU free; files the GPU cannot "
                                  "decode (AV1, 10-bit H.264) or a missing GPU fall back to the CPU, and anything "
                                  "the GPU flags is decoded again on the CPU. The GPU hides damage inside a "
                                  "frame, so a GPU check is less thorough than a CPU one.",
                "input_type":     "select",
                "select_options": [
                    {"value": "cuda", "label": "NVIDIA GPU, CPU as backup"},
                    {"value": "none", "label": "CPU only (most thorough)"},
                ],
            },
            "fix_mode": {
                "label":          "When a problem is found",
                "input_type":     "select",
                "select_options": [
                    {"value": "fix", "label": "Fix it (the original is kept if the fix is no better)"},
                    {"value": "report", "label": "Report only, never change files"},
                ],
            },
            "fail_unfixable": {
                "label": "Mark the task failed when a damaged file cannot be fixed (so it shows in Unmanic's history)",
            },
            "reencode_damaged": {
                "label": "Re-encode damaged audio or video streams (only those streams; slow for video)",
            },
            "drop_broken_streams": {
                "label": "Drop streams that cannot be decoded at all (never the last video or audio)",
            },
            "min_errors": {
                "label":          "Decode errors in a stream before it is re-encoded",
                "input_type":     "slider",
                "slider_options": {"min": 1, "max": 100, "step": 1},
            },
            "video_encoder": {
                "label":          "Video encoder for re-encoding",
                "input_type":     "select",
                "select_options": [
                    {"value": "match", "label": "Match the source (H.264 to x264, HEVC to x265)"},
                    {"value": "libx264", "label": "x264"},
                    {"value": "libx265", "label": "x265"},
                ],
            },
            "encode_hwaccel": {
                "label":          "Re-encode video on",
                "input_type":     "select",
                "select_options": [
                    {"value": "nvenc", "label": "NVIDIA GPU (NVENC), the CPU if the GPU fails"},
                    {"value": "none", "label": "CPU only"},
                ],
            },
            "video_crf": {
                "label":          "Video quality (CRF, lower is better)",
                "input_type":     "slider",
                "slider_options": {"min": 10, "max": 30, "step": 1},
            },
            "video_preset": {
                "label":          "Video encoder preset",
                "input_type":     "select",
                "select_options": [{"value": v, "label": v} for v in
                                   ("veryfast", "faster", "fast", "medium", "slow", "slower")],
            },
            "audio_encoder": {
                "label":          "Audio encoder for re-encoding",
                "input_type":     "select",
                "select_options": [
                    {"value": "match", "label": "Match the source (DTS becomes AC3, TrueHD becomes FLAC)"},
                    {"value": "aac", "label": "AAC"},
                    {"value": "ac3", "label": "AC3"},
                    {"value": "flac", "label": "FLAC"},
                ],
            },
            "output_container": {
                "label":          "Container for fixed files",
                "input_type":     "select",
                "select_options": [
                    {"value": "keep", "label": "Keep the original container"},
                    {"value": "mkv", "label": "Matroska (.mkv), the most forgiving"},
                ],
            },
            "extensions": {"label": "File extensions to check (comma separated)"},
            "exclude": {
                "label":       "Paths to skip (comma separated)",
                "description": "A plain name skips any folder or file of that name, e.g. _original. "
                               "A pattern with * or / is matched against the whole path, e.g. */Extras/* "
                               "or /library/movie/. Case does not matter.",
            },
            "ffmpeg": {"label": "ffmpeg command or path"},
            "ffprobe": {"label": "ffprobe command or path"},
            "overseer_url": {
                "label":       "Overseer URL (optional), e.g. http://overseer:8099",
                "description": "Each result is sent to Overseer's /api/ingest as source import:unmanic.",
            },
            "overseer_token": {"label": "Overseer ingest token (ovs_...)"},
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _settings(library_id):
    return Settings(library_id=library_id)


def _profile_dir(settings):
    try:
        return settings.get_profile_directory()
    except Exception:  # older Unmanic
        d = os.path.join(os.path.expanduser("~"), ".unmanic", "userdata", PLUGIN_ID)
        os.makedirs(d, exist_ok=True)
        return d


def _cfg(settings, check):
    cfg = dict(doctor.DEFAULTS)
    get = settings.get_setting
    cfg.update({
        "ffmpeg":              get("ffmpeg") or "ffmpeg",
        "ffprobe":             get("ffprobe") or "ffprobe",
        "check":               check,
        "hwaccel":             get("decode_hwaccel") or "cuda",
        "fix":                 get("fix_mode") != "report",
        "reencode_damaged":    bool(get("reencode_damaged")),
        "drop_broken_streams": bool(get("drop_broken_streams")),
        "min_errors":          int(get("min_errors") or 1),
        "video_encoder":       get("video_encoder") or "match",
        "video_crf":           int(get("video_crf") or 18),
        "video_preset":        get("video_preset") or "medium",
        "video_hwaccel":       get("encode_hwaccel") or "nvenc",
        "audio_encoder":       get("audio_encoder") or "match",
    })
    return cfg


def _wanted(settings, path):
    exts = {e.strip().lower().lstrip(".") for e in (settings.get_setting("extensions") or "").split(",") if e.strip()}
    if os.path.splitext(path)[1].lower().lstrip(".") not in exts:
        return False
    return not doctor.is_excluded(path, settings.get_setting("exclude"))


def _key(path):
    return hashlib.sha1(os.path.abspath(path).encode("utf-8", "surrogateescape")).hexdigest()


def _report_path(settings, original):
    return os.path.join(_profile_dir(settings), "reports", _key(original) + ".json")


_db_lock = threading.Lock()


def _db(settings):
    conn = sqlite3.connect(os.path.join(_profile_dir(settings), "checked.db"), timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER,"
                 " status TEXT, depth TEXT, checked_at TEXT, summary TEXT)")
    return conn


def _remember(settings, path, status, depth, summary=""):
    try:
        st = os.stat(path)
    except OSError:
        return
    with _db_lock:
        conn = _db(settings)
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?)",
                             (path, st.st_size, int(st.st_mtime), status, depth,
                              time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), summary[:500]))
        finally:
            conn.close()


def _already_checked(settings, path):
    try:
        st = os.stat(path)
    except OSError:
        return True
    with _db_lock:
        conn = _db(settings)
        try:
            row = conn.execute("SELECT size, mtime, status FROM files WHERE path = ?", (path,)).fetchone()
        finally:
            conn.close()
    return bool(row and row[0] == st.st_size and row[1] == int(st.st_mtime))


def _summary(findings):
    parts = []
    for f in findings:
        where = "stream %s" % f["stream"] if f.get("stream") is not None else "container"
        parts.append("%s in %s x%d" % (f["kind"], where, f["count"]))
    return ", ".join(parts)


SERIOUS = doctor.SERIOUS + ("index", "unreadable")


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------

def on_library_management_file_test(data, **kwargs):
    """Queue files that look damaged.

    data: library_id, path, issues, add_file_to_pending_tasks, priority_score, shared_info
    """
    path = data.get("path")
    settings = _settings(data.get("library_id"))
    if not path or not _wanted(settings, path):
        return data
    if _already_checked(settings, path):
        return data

    mode = settings.get_setting("library_screen") or "quick"
    if mode == "all":
        data["add_file_to_pending_tasks"] = True
        data["issues"].append({"id": PLUGIN_ID, "message": "not checked by Media Doctor yet: '{}'".format(path)})
        return data

    cfg = _cfg(settings, "quick")
    try:
        if mode == "probe":
            info = doctor.probe(path, cfg)
            findings = doctor.probe_findings(info)
        else:
            info, check, findings = doctor.examine(path, cfg)
    except Exception as e:
        logger.warning("Could not check '%s': %s", path, e)
        return data

    serious = [f for f in findings if f["kind"] in SERIOUS]
    if serious:
        data["add_file_to_pending_tasks"] = True
        data["issues"].append({"id": PLUGIN_ID,
                               "message": "damaged ({}): '{}'".format(_summary(serious), path)})
        # damaged files first
        data["priority_score"] = data.get("priority_score", 0) + 100
    else:
        _remember(settings, path, "clean", mode)
    return data


def on_worker_process(data, **kwargs):
    """Decode the file, then fix what was found.

    data: worker_log, library_id, exec_command, command_progress_parser,
          file_in, file_out, original_file_path, repeat
    """
    file_in = data.get("file_in")
    original = data.get("original_file_path") or file_in
    settings = _settings(data.get("library_id"))
    if not file_in or not _wanted(settings, original):
        return data

    file_out = data.get("file_out")
    if settings.get_setting("output_container") == "mkv":
        file_out = os.path.splitext(file_out)[0] + ".mkv"
        data["file_out"] = file_out

    cfg = _cfg(settings, settings.get_setting("worker_check") or "full")
    cmd = [sys.executable, DOCTOR, "run", file_in, "--output", file_out,
           "--report", _report_path(settings, original),
           "--settings", json.dumps(cfg), "--bare-progress"]
    if settings.get_setting("fail_unfixable"):
        cmd.append("--fail-unfixable")
    data["exec_command"] = cmd
    # Unmanic's default parser reads the bare percentages doctor.py prints.
    return data


def on_postprocessor_task_results(data, **kwargs):
    """Remember the result and send it on.

    data: library_id, task_processing_success, file_move_processes_success,
          destination_files, source_data
    """
    source = (data.get("source_data") or {}).get("abspath")
    if not source:
        return data
    settings = _settings(data.get("library_id"))
    report_file = _report_path(settings, source)
    try:
        with open(report_file) as f:
            report = json.load(f)
    except (OSError, ValueError):
        return data

    status = report.get("status", "unknown")
    depth = (report.get("check") or {}).get("mode", "")
    summary = _summary([f for f in report.get("findings", []) if f["kind"] in SERIOUS])
    remembered = False
    if data.get("task_processing_success") and data.get("file_move_processes_success"):
        for dest in data.get("destination_files") or []:
            if os.path.exists(dest):
                _remember(settings, dest, status, depth, summary)
                remembered = True
    if not remembered and os.path.exists(source):
        # failed or unfixable: remember it so the next scan does not queue it again
        _remember(settings, source, status, depth, summary)

    record = {k: report.get(k) for k in ("path", "status", "checked_at", "findings", "plan", "attempts", "probe")}
    record["destination_files"] = data.get("destination_files")
    try:
        with open(os.path.join(_profile_dir(settings), "history.jsonl"), "a") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except OSError as e:
        logger.warning("Could not write history: %s", e)

    logger.info("Media Doctor: %s %s %s", status, source, summary)
    _send_to_overseer(settings, report, data.get("destination_files") or [])
    return data


def _send_to_overseer(settings, report, destinations):
    url = (settings.get_setting("overseer_url") or "").rstrip("/")
    token = settings.get_setting("overseer_token") or ""
    if not url or not token:
        return
    serious = [f for f in report.get("findings", []) if f["kind"] in SERIOUS]
    name = os.path.basename(report.get("path") or "")
    text = "Media Doctor: {} is {}".format(name, report.get("status"))
    if serious:
        text += " ({})".format(_summary(serious))
    attempts = report.get("attempts") or []
    if attempts:
        text += ". Tried: " + " | ".join("; ".join(a["plan"]["actions"]) for a in attempts if a.get("plan"))
    body = {
        "id": "media-doctor:{}:{}".format(_key(report.get("path") or ""), report.get("checked_at")),
        "ts": report.get("checked_at"),
        "kind": "media_check",
        "text": text,
        "data": {
            "path": report.get("path"),
            "status": report.get("status"),
            "findings": report.get("findings"),
            "probe": report.get("probe"),
            "check": report.get("check"),
            "actions": [a.get("plan", {}).get("actions") for a in attempts],
            "verify": [a.get("verify", {}).get("errors_after") for a in attempts],
            "destination_files": destinations,
        },
    }
    req = urllib.request.Request(url + "/api/ingest?name=unmanic", data=json.dumps(body, default=str).encode(),
                                 headers={"Authorization": "Bearer " + token,
                                          "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except Exception as e:
        logger.warning("Media Doctor could not reach Overseer at %s: %s", url, e)
