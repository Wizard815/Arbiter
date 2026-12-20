#!/usr/bin/env python3
"""
Media Doctor: find and fix broken media files with ffprobe and ffmpeg.

It works in three steps:

1. probe:  ffprobe reads the container and the streams.
2. check:  ffmpeg decodes the file to nowhere (`-f null -`), the way a player
           would, and every warning is sorted into a kind of problem
           (corrupt data, bad timestamps, a truncated file, a broken stream).
           "full" decodes all of it; "quick" decodes a few short pieces.
3. fix:    from what was found it picks the gentlest repair that can work
           (a remux, regenerated timestamps, dropping a broken stream,
           re-encoding only the damaged streams), runs it to a temp file,
           checks the result again, and keeps it only if it is better.

Only the standard library is used, so it runs inside Unmanic's container and
also on its own:

    python3 doctor.py check movie.mkv
    python3 doctor.py run movie.mkv --output fixed.mkv --report report.json

Progress is printed as `progress: NN` lines, which the Unmanic plugin reads.
"""

import argparse
import json
import os
import fnmatch
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

VERSION = "0.1.5"

DEFAULTS = {
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffprobe",
    "check": "full",              # full | quick
    "quick_segments": 5,          # pieces decoded by a quick check
    "quick_segment_seconds": 12,
    "decode_threads": 0,          # 0 lets ffmpeg decide
    "hwaccel": "none",            # none | cuda (NVIDIA decode, CPU as backup)
    "fix": True,                  # False reports only
    "min_errors": 1,              # errors in a stream before it is re-encoded
    "truncation_errors": 10,      # in a truncated file, this many errors are just the cut
    "drop_broken_streams": True,
    "reencode_damaged": True,
    "video_encoder": "match",     # match | libx264 | libx265
    "video_crf": 18,
    "video_preset": "medium",
    "video_hwaccel": "none",      # none | nvenc (NVIDIA encode, the CPU as backup)
    "audio_encoder": "match",     # match | aac | ac3 | flac
    "output_container": "keep",   # keep | mkv (the plugin picks the out path)
    "verify": True,
    "min_duration_ratio": 0.97,   # a fix may not lose more than this
    "max_ffmpeg_mb": 6144,        # RAM one ffmpeg may hold before it is stopped (0 = no limit)
}

# --------------------------------------------------------------------------
# Paths to leave alone
# --------------------------------------------------------------------------

GLOB_CHARS = set("*?[")


def exclude_patterns(value):
    """Turn a setting (comma or newline separated text, or a list) into patterns."""
    if not value:
        return []
    if isinstance(value, str):
        value = re.split(r"[,\n]", value)
    return [p.strip() for p in value if p and p.strip()]


def is_excluded(path, patterns):
    """True when `path` matches one of `patterns` (case-insensitive).

    A plain name such as `_original` matches any folder or file of that name
    anywhere in the path. A pattern with `*`, `?`, `[` or `/` is a glob
    matched against the whole absolute path, e.g. `*/Extras/*` or
    `/library/movie/*` (a pattern ending in `/` covers everything below it)."""
    pats = exclude_patterns(patterns)
    if not pats:
        return False
    full = os.path.abspath(path).replace("\\", "/").lower()
    parts = [p for p in full.split("/") if p]
    for pat in pats:
        p = pat.replace("\\", "/").lower()
        if GLOB_CHARS & set(p) or "/" in p:
            if fnmatch.fnmatchcase(full, p) or fnmatch.fnmatchcase(full, p.rstrip("/") + "/*"):
                return True
        elif p in parts:
            return True
    return False


# --------------------------------------------------------------------------
# Sorting ffmpeg's messages
# --------------------------------------------------------------------------

KIND_PATTERNS = [
    ("truncated", re.compile(
        r"ended prematurely|Truncating packet|partial file|moov atom not found|"
        r"unexpected end|Unexpected EOF|stream ends prematurely|"
        r"Packet mismatch|incomplete frame|Invalid data at end", re.I)),
    ("timestamps", re.compile(
        r"non[- ]?monoton|Timestamps are unset|pts has no value|"
        r"Invalid timestamp|out of order|invalid dts|invalid pts|pts < dts|"
        r"Past duration .* too large|Discontinuity|DTS \d+ [<>]", re.I)),
    ("broken_stream", re.compile(
        r"Could not find codec parameters|unspecified pixel format|"
        r"unknown codec|no decoder|Decoder \(codec .*\) not found|"
        r"unsupported codec|Failed to open codec", re.I)),
    ("corrupt", re.compile(
        r"error while decoding|corrupt|Invalid data found|concealing|"
        r"Error submitting packet|decode_slice|missing picture|no frame|"
        r"channel element|Reserved bit|Prediction is not allowed|"
        r"Number of bands|invalid band|Error decoding|illegal|overread|"
        r"damaged|non-existing PPS|non-existing SPS|mmco|sps_id|pps_id|"
        r"Invalid NAL|ac-tex|marker does not match|Header missing|"
        r"Error parsing|invalid (?:frame|block|sample|header|band|value)|"
        r"left block unavailable|top block unavailable|"
        r"out of range intra|Frame num gap|CRC mismatch|checksum|"
        r"exponent|Error while processing|Too many bits|"
        r"Could not get frame|cabac decode", re.I)),
]

# Lines that look alarming but say nothing about the file being damaged.
IGNORE = re.compile(
    r"Guessed Channel Layout|Estimating duration from bitrate|"
    r"deprecated pixel format|No accelerated colorspace|"
    r"Stream #\d+:\d+ \(.*\) -> |Press \[q\]|Output #0|"
    r"Multiple frames in a packet|Application provided duration|"
    r"Starting second pass|frame size not set|Could not update timestamps for skipped samples|"
    r"Could not update timestamps for discarded samples|"
    r"SEI type|unknown SEI|User data unregistered|"
    r"Last message repeated", re.I)

# Decoding that starts in the middle of a file (a quick check's pieces) meets
# frames whose references came before the seek point; these lines are the
# decoder saying so, not damage.
SEEK_BENIGN = re.compile(
    r"non monotonically increasing dts|"  # the first frames after a seek, not the file
    r"mmco: unref short failure|co located POCs unavailable|"
    r"reference picture missing|Missing reference picture|"
    r"number of reference frames \(\d+\+\d+\) exceeds max|"
    r"Frame num gap|no frame!", re.I)

# "for stream 3", "for input stream 46": which stream a demuxer complaint is about
COMPLAINT_STREAM = re.compile(r"for (?:input )?stream #?(?:\d+:)?(\d+)", re.I)
NON_AV_WORDS = re.compile(r"\((?:Subtitle|Attachment|Data):", re.I)

STREAM_PREFIX = re.compile(r"^\[(?:v|a|s|d|t)?ist#\d+:(\d+)(?:/[\w-]+)? @")
STREAM_MSG = re.compile(r"(?:stream|Stream) #?\d+:(\d+)")
CODEC_PREFIX = re.compile(r"^\[([\w.,-]+) @ 0x[0-9a-f]+\]")
REPEAT = re.compile(r"Last message repeated (\d+) times")

SERIOUS = ("corrupt", "truncated", "timestamps", "broken_stream")


class Log:
    """Messages for people (stderr when run by hand, the worker log in Unmanic)."""

    quiet = False
    bare_progress = False   # Unmanic's progress parser wants bare numbers

    @classmethod
    def say(cls, *parts):
        if not cls.quiet:
            print("[media-doctor]", *parts, flush=True)


def classify(line):
    if IGNORE.search(line):
        return None
    for kind, pattern in KIND_PATTERNS:
        if pattern.search(line):
            return kind
    return None


def about_non_av(line, non_av):
    """True when a complaint is about a subtitle, attachment or data stream.

    Media Doctor never decodes those, and ffprobe routinely says it "could not
    find codec parameters" for image subtitles (PGS) or fonts, so such lines
    are not damage."""
    if NON_AV_WORDS.search(line):
        return True
    m = COMPLAINT_STREAM.search(line)
    return bool(m and int(m.group(1)) in non_av)


def non_av_streams(info):
    return {s.get("index") for s in info.get("streams", []) if s.get("codec_type") not in ("video", "audio")}


def stream_of(line, codec_streams):
    """Which input stream a message is about, if we can tell."""
    m = STREAM_PREFIX.match(line)
    if m:
        return int(m.group(1))
    m = STREAM_MSG.search(line)
    if m and "#" in line:
        return int(m.group(1))
    m = CODEC_PREFIX.match(line)
    if m:
        name = m.group(1)
        hits = codec_streams.get(name)
        if hits and len(hits) == 1:
            return hits[0]
        if hits:
            return tuple(hits)  # shared codec: every stream of it
    return None


class Tally:
    """Counts problems by kind and stream, keeping a few sample lines."""

    def __init__(self, codec_streams, max_samples=30, non_av=()):
        self.codec_streams = codec_streams
        self.counts = {}      # (kind, stream or None) -> count
        self.samples = []
        self.max_samples = max_samples
        self.last_key = None
        self.lines = 0
        self.non_av = set(non_av)
        self.after_seek = False   # set while decoding a piece that did not start at 0

    def feed(self, line):
        line = line.rstrip()
        if not line:
            return
        self.lines += 1
        rep = REPEAT.search(line)
        if rep and self.last_key:
            for key in self.last_key:
                self.counts[key] = self.counts.get(key, 0) + int(rep.group(1))
            return
        kind = classify(line)
        if kind == "broken_stream" and about_non_av(line, self.non_av):
            kind = None
        if kind and self.after_seek and SEEK_BENIGN.search(line):
            kind = None
        if not kind:
            self.last_key = None
            return
        where = stream_of(line, self.codec_streams)
        keys = [(kind, s) for s in where] if isinstance(where, tuple) else [(kind, where)]
        for key in keys:
            self.counts[key] = self.counts.get(key, 0) + 1
        self.last_key = keys
        if len(self.samples) < self.max_samples:
            self.samples.append(line[:300])

    def total(self, kinds=SERIOUS):
        return sum(n for (k, _), n in self.counts.items() if k in kinds)

    def as_list(self):
        return [{"kind": k, "stream": s, "count": n}
                for (k, s), n in sorted(self.counts.items(), key=lambda kv: (kv[0][0], -1 if kv[0][1] is None else kv[0][1]))]


# --------------------------------------------------------------------------
# Running ffmpeg with progress
# --------------------------------------------------------------------------

_children = []


def _stop_children(signum, _frame):
    for p in list(_children):
        try:
            p.kill()
        except OSError:
            pass
    sys.exit(128 + signum)


class DecodeAborted(RuntimeError):
    """ffmpeg was stopped from outside (memory watchdog, OOM killer, a signal).
    Nothing is known about the file then: never treat it as damage."""


def _rss_mb(pid):
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def run_ffmpeg(cmd, duration, on_line, on_progress=None, max_mb=None):
    """Run ffmpeg with `-progress pipe:1`; stderr lines go to on_line.

    A watchdog kills ffmpeg once it holds more than max_mb of RAM (default
    DEFAULTS["max_ffmpeg_mb"]; 0 = no limit) and raises DecodeAborted, as
    does any death by signal. 2026-12-11: a decode check grew to 116 GB and
    hung the whole server.

    Returns (returncode, seconds decoded)."""
    if max_mb is None:
        max_mb = DEFAULTS["max_ffmpeg_mb"]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True,
                            errors="replace")
    _children.append(proc)
    over = []

    def read_err():
        for line in proc.stderr:
            on_line(line)

    def watch():
        while proc.poll() is None:
            mb = _rss_mb(proc.pid)
            if mb > max_mb:
                over.append(mb)
                try:
                    proc.kill()
                except OSError:
                    pass
                return
            time.sleep(0.5)

    t = threading.Thread(target=read_err, daemon=True)
    t.start()
    if max_mb:
        threading.Thread(target=watch, daemon=True).start()
    reached = 0.0
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        if key in ("out_time_us", "out_time_ms") and value.strip().lstrip("-").isdigit():
            reached = max(reached, int(value) / 1_000_000)
            if on_progress and duration:
                on_progress(min(reached / duration, 1.0))
    proc.wait()
    t.join(timeout=5)
    proc.stdout.close()
    proc.stderr.close()
    _children.remove(proc)
    if over:
        raise DecodeAborted("ffmpeg used %d MB of RAM (limit %d MB) and was stopped" % (over[0], max_mb))
    if proc.returncode is not None and proc.returncode < 0:
        raise DecodeAborted("ffmpeg was killed by signal %d" % -proc.returncode)
    return proc.returncode, reached


# --------------------------------------------------------------------------
# Probe
# --------------------------------------------------------------------------

def probe(path, cfg):
    cmd = [cfg["ffprobe"], "-hide_banner", "-v", "warning", "-print_format", "json",
           "-show_format", "-show_streams", path]
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           universal_newlines=True, errors="replace", timeout=300)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "ffprobe took more than 5 minutes", "streams": [], "format": {}, "warnings": []}
    warnings = [l for l in p.stderr.splitlines() if l.strip()]
    try:
        data = json.loads(p.stdout or "{}")
    except ValueError:
        data = {}
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    ok = p.returncode == 0 and bool(streams)
    error = None
    if not ok:
        error = (warnings[-1] if warnings else "ffprobe could not read the file")
    info = {"ok": ok, "error": error, "streams": streams, "format": fmt, "warnings": warnings}
    if ok:
        info["av_tail"] = av_tail(path, info, cfg)
    return info


def av_tail(path, info, cfg, window=900):
    """Where audio/video packets really stop, when no A/V stream says how long
    it is. Subtitle tracks often run past the picture and stretch the file's
    length; without this a full decode called such files cut off.

    Returns None when the streams carry their own length, or when the data
    itself ends early (a real cut: the file length stays the yardstick)."""
    av = streams_av(info)
    if not av or any(stream_seconds(s) for s in av):
        return None
    total = media_duration(info)
    if not total or total <= 30:
        return None
    start = max(0.0, total - window)
    cmd = [cfg["ffprobe"], "-v", "error", "-read_intervals", "%.3f%%" % start,
           "-show_entries", "packet=stream_index,pts_time,duration_time", "-of", "csv=p=0", path]
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           universal_newlines=True, errors="replace", timeout=300)
    except subprocess.TimeoutExpired:
        return None
    av_idx = {s.get("index") for s in av}
    last_av = last_any = 0.0
    for line in p.stdout.splitlines():
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            idx = int(parts[0])
            end = float(parts[1]) + ((fnum(parts[2]) or 0.0) if len(parts) > 2 else 0.0)
        except ValueError:
            continue
        last_any = max(last_any, end)
        if idx in av_idx:
            last_av = max(last_av, end)
    if not last_av or last_any < total * 0.98:
        return None
    return last_av


def streams_av(info):
    return [s for s in info.get("streams", [])
            if is_av(s)]


def fnum(value):
    try:
        v = float(value)
        return v if v == v and v >= 0 else None
    except (TypeError, ValueError):
        return None


def stream_seconds(s):
    """How long one stream says it is (None if it does not say)."""
    d = fnum(s.get("duration"))
    if d:
        return d
    for k, v in (s.get("tags") or {}).items():
        if k.upper().startswith("DURATION"):
            m = re.match(r"(\d+):(\d+):([\d.]+)", v or "")
            if m:
                return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return None


def av_end(info):
    """Where the picture and sound end. A subtitle track can run past them
    and stretch the file's length, and nothing can be decoded out there."""
    ends = [stream_seconds(s) for s in info.get("streams", [])
            if is_av(s)]
    ends = [e for e in ends if e]
    if ends:
        return max(ends)
    return info.get("av_tail") or media_duration(info)


def segment_maps(info, start):
    """Video plus the audio tracks that still have sound at `start`. A short
    track (a commentary that stops early) has no frames there, and that makes
    ffmpeg stop reporting progress for the whole piece."""
    maps = video_maps(info)
    for s in info.get("streams", []):
        if s.get("codec_type") == "audio":
            end = stream_seconds(s)
            if start <= 0 or end is None or end > start + 1:
                maps += ["-map", "0:%d" % s["index"]]
    return maps + ["-sn", "-dn"]


def media_duration(info):
    d = fnum(info["format"].get("duration"))
    if d:
        return d
    best = 0.0
    for s in info["streams"]:
        best = max(best, fnum(s.get("duration")) or 0.0)
        tags = s.get("tags") or {}
        for k, v in tags.items():
            if k.upper().startswith("DURATION"):
                m = re.match(r"(\d+):(\d+):([\d.]+)", v or "")
                if m:
                    best = max(best, int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)))
    return best or None


STILL_CODECS = {"mjpeg", "png", "bmp", "gif", "webp", "tiff", "jpegls"}


def is_still(s):
    """A picture rather than a film: cover art, or a still image stored as an
    ordinary video stream (mjpeg with no length). It has one frame at 0, so
    decoding it would hold ffmpeg's progress at 0 for the whole file."""
    if s.get("codec_type") != "video":
        return False
    if (s.get("disposition") or {}).get("attached_pic"):
        return True
    return s.get("codec_name") in STILL_CODECS and not (stream_seconds(s) or 0) > 1


def video_maps(info):
    """-map options for every real video stream (no stills)."""
    out = []
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and not is_still(s):
            out += ["-map", "0:%d" % s["index"]]
    return out


def is_av(s):
    if s.get("codec_type") == "video":
        return not is_still(s)
    return s.get("codec_type") == "audio"


def probe_findings(info):
    """Problems ffprobe alone can see."""
    out = []
    if not info["ok"]:
        out.append({"kind": "unreadable", "stream": None, "count": 1, "detail": info["error"]})
        return out
    streams = info["streams"]
    if not any(is_av(s) for s in streams):
        out.append({"kind": "broken_stream", "stream": None, "count": 1,
                    "detail": "no audio or video stream"})
    elif any(s.get("codec_type") == "video" and is_av(s) for s in streams) and \
            not any(s.get("codec_type") == "audio" for s in streams):
        # a video with no sound at all: nothing to repair, but worth knowing
        out.append({"kind": "no_audio", "stream": None, "count": 1,
                    "detail": "the file has video but no audio track"})
    for s in streams:
        i, t, codec = s.get("index"), s.get("codec_type"), s.get("codec_name")
        why = None
        if t in ("video", "audio") and (not codec or codec == "none"):
            why = "stream has no codec"
        elif t == "video" and not is_still(s) and (
                not s.get("width") or not s.get("height")):
            why = "video stream has no size"
        elif t == "audio" and (not s.get("channels") or not fnum(s.get("sample_rate"))):
            why = "audio stream has no channels or sample rate"
        if why:
            out.append({"kind": "broken_stream", "stream": i, "count": 1, "detail": why})
    if media_duration(info) is None:
        out.append({"kind": "index", "stream": None, "count": 1,
                    "detail": "the container does not say how long it is"})
    non_av = non_av_streams(info)
    for w in info["warnings"]:
        kind = classify(w)
        if kind == "broken_stream" and about_non_av(w, non_av):
            continue
        if kind:
            out.append({"kind": kind, "stream": None, "count": 1, "detail": w[:300]})
    return out


def codec_map(info):
    m = {}
    for s in info["streams"]:
        name = s.get("codec_name")
        if name:
            m.setdefault(name, []).append(s.get("index"))
    # demuxer names (e.g. "matroska,webm") stay container-level (None)
    return m


# --------------------------------------------------------------------------
# Decode check ("almost watching")
# --------------------------------------------------------------------------

def _decode_pass(path, info, cfg, progress=None, gpu=False):
    """Decode audio and video to nowhere and sort every complaint.

    With gpu=True the video goes through NVDEC; lines saying the GPU could
    not be used set "gpu_failed" instead of counting as problems."""
    duration = av_end(info) or 0.0
    tally = Tally(codec_map(info), non_av=non_av_streams(info))
    gpu_failed = []

    def feed(line):
        if gpu and GPU_FAILED.search(line):
            if not gpu_failed:
                gpu_failed.append(line.strip()[:300])
            return
        tally.feed(line)
    base = [cfg["ffmpeg"], "-nostdin", "-hide_banner", "-nostats", "-v", "warning",
            "-progress", "pipe:1"]
    threads = ["-threads", str(cfg["decode_threads"])] if cfg["decode_threads"] else []
    if gpu:
        # frames stay on the card: nothing is copied back just to be thrown away
        threads += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    # stills (cover art, mjpeg pictures) are left out: one frame at 0 holds
    # ffmpeg's progress there, and after a seek they have no frames at all;
    # either way the file looked cut off
    maps = video_maps(info) + ["-map", "0:a?", "-sn", "-dn"]
    started = time.time()
    mode = cfg["check"]
    reached_total = 0.0
    tail_short = False
    rcs = []

    if mode == "quick" and duration and duration > cfg["quick_segments"] * cfg["quick_segment_seconds"] * 2:
        n = max(2, int(cfg["quick_segments"]))
        seg = float(cfg["quick_segment_seconds"])
        points = [0.0] + [duration * k / (n - 1) for k in range(1, n - 1)] + [max(0.0, duration - seg)]
        for k, start in enumerate(points):
            cmd = (base + threads + ["-ss", "%.3f" % start, "-i", path, "-t", "%.3f" % seg]
                   + segment_maps(info, start) + ["-f", "null", "-"])

            def piece(f, k=k):
                if progress:
                    progress((k + f) / len(points))
            tally.after_seek = start > 0
            rc, reached = run_ffmpeg(cmd, seg, feed, piece, cfg.get("max_ffmpeg_mb"))
            tally.after_seek = False
            rcs.append(rc)
            reached_total += reached
            if k == len(points) - 1 and reached < min(seg, duration - start) * 0.5:
                tail_short = True
        decoded = None  # a quick check does not know the real length
    else:
        mode = "full"
        cmd = base + threads + ["-i", path] + maps + ["-f", "null", "-"]
        rc, reached = run_ffmpeg(cmd, duration, feed, progress, cfg.get("max_ffmpeg_mb"))
        rcs.append(rc)
        decoded = reached

    findings = tally.as_list()
    if decoded is not None and duration and decoded < duration * 0.98 and duration - decoded > 2:
        findings.append({"kind": "truncated", "stream": None, "count": 1,
                         "detail": "decoding stopped at %.1fs of %.1fs" % (decoded, duration)})
    if tail_short:
        findings.append({"kind": "truncated", "stream": None, "count": 1,
                         "detail": "the last %.0fs could not be decoded" % cfg["quick_segment_seconds"]})
    if any(rc not in (0, None) for rc in rcs) and not findings:
        findings.append({"kind": "corrupt", "stream": None, "count": 1,
                         "detail": "ffmpeg stopped with an error while decoding"})
    return {
        "mode": mode,
        "seconds": round(time.time() - started, 1),
        "duration": duration,
        "decoded": decoded,
        "findings": findings,
        "serious": sum(f["count"] for f in findings if f["kind"] in SERIOUS),
        "samples": tally.samples,
        "decoder": "gpu" if gpu else "cpu",
        "gpu_failed": gpu_failed[0] if gpu_failed else None,
    }


# What NVDEC on the Tesla P4 (Pascal) decodes; anything else stays on the CPU.
# H.264 only 8-bit 4:2:0 (no Hi10/4:2:2); no AV1 at all.
GPU_CODECS = {
    "h264":       {"yuv420p", "yuvj420p"},
    "hevc":       {"yuv420p", "yuvj420p", "yuv420p10le"},
    "vp9":        {"yuv420p", "yuv420p10le"},
    "vp8":        {"yuv420p"},
    "mpeg2video": {"yuv420p"},
    "mpeg1video": {"yuv420p"},
    "mpeg4":      {"yuv420p"},
    "vc1":        {"yuv420p"},
}
CPU_CONFIRMS = ("corrupt", "broken_stream")
GPU_FAILED = re.compile(
    r"hwaccel initiali[sz]ation returned error|Failed setup for format cuda|"
    r"No device available for decoder|Hardware device setup failed|Device creation failed|"
    r"CUDA_ERROR|cuInit|lacking required capabilities|doesn't support hardware accelerated|"
    r"Failed to get pixel format|nvdec|cuvid", re.I)


def gpu_suits(info):
    """True when every video stream is one the GPU can decode."""
    video = [s for s in info["streams"] if s.get("codec_type") == "video" and not is_still(s)]
    if not video:
        return False
    return all(s.get("pix_fmt") in GPU_CODECS.get(s.get("codec_name"), ()) for s in video)


def decode_check(path, info, cfg, progress=None):
    """Decode check: GPU first when enabled, the CPU as backup.

    The GPU decoder hides damage inside a frame instead of reporting it, so
    anything the GPU pass flags is decoded again on the CPU, whose counts
    the fix is planned from."""
    if cfg.get("hwaccel") != "cuda" or not gpu_suits(info):
        return _decode_pass(path, info, cfg, progress)
    started = time.time()
    res = _decode_pass(path, info, cfg, progress, gpu=True)
    if res["gpu_failed"]:
        Log.say("GPU decode failed, checking on the CPU:", res["gpu_failed"])
        why = res["gpu_failed"]
        res = _decode_pass(path, info, cfg, progress)
        res["decoder"] = "cpu (gpu failed)"
        res["gpu_failed"] = why
    elif any(f["kind"] in CPU_CONFIRMS for f in res["findings"]):
        # only decode damage depends on the decoder; a cut file or bad
        # timestamps look the same on both, so those are not decoded twice
        Log.say("GPU decode found damage, confirming on the CPU")
        res = _decode_pass(path, info, cfg, progress)
        res["decoder"] = "gpu, confirmed on cpu"
    res["seconds"] = round(time.time() - started, 1)
    return res


# --------------------------------------------------------------------------
# Planning a fix
# --------------------------------------------------------------------------

VIDEO_MATCH = {"h264": "libx264", "hevc": "libx265", "mpeg4": "libx264", "mpeg2video": "libx264",
               "vc1": "libx264", "msmpeg4v3": "libx264", "av1": "libx265", "vp9": "libx265"}
AUDIO_MATCH = {"aac": "aac", "ac3": "ac3", "eac3": "eac3", "mp3": "libmp3lame", "mp2": "libmp3lame",
               "opus": "libopus", "vorbis": "libvorbis", "flac": "flac", "dts": "ac3",
               "truehd": "flac", "pcm_s16le": "pcm_s16le", "pcm_s24le": "pcm_s24le", "alac": "alac"}
TEN_BIT = re.compile(r"10le|10be|p010")


def encoders(cfg):
    try:
        p = subprocess.run([cfg["ffmpeg"], "-hide_banner", "-encoders"], capture_output=True,
                           universal_newlines=True, errors="replace", timeout=60)
        return set(re.findall(r"^\s*[VAS][\w.]{5}\s+(\S+)", p.stdout, re.M))
    except (OSError, subprocess.TimeoutExpired):
        return set()


def stream_counts(findings):
    per = {}
    for f in findings:
        if f["kind"] in ("corrupt", "broken_stream") and isinstance(f.get("stream"), int):
            per.setdefault(f["stream"], {}).setdefault(f["kind"], 0)
            per[f["stream"]][f["kind"]] += f["count"]
    return per


NVENC = {"libx264": "h264_nvenc", "libx265": "hevc_nvenc"}


def video_codec_args(s, out_idx, cfg, have):
    enc = cfg["video_encoder"]
    if enc == "match":
        enc = VIDEO_MATCH.get(s.get("codec_name"), "libx264")
    if have and enc not in have:
        enc = "libx264" if "libx264" in have else "mpeg4"
    gpu = NVENC.get(enc) if cfg.get("video_hwaccel") == "nvenc" else None
    if gpu and (not have or gpu in have):
        # constant quality on the GPU, about the same look as the CPU's CRF
        args = ["-c:%d" % out_idx, gpu, "-preset:%d" % out_idx, "p5", "-rc:%d" % out_idx, "vbr",
                "-cq:%d" % out_idx, str(cfg["video_crf"] + 1), "-b:%d" % out_idx, "0"]
        ten = TEN_BIT.search(s.get("pix_fmt") or "") and gpu == "hevc_nvenc"
        args += ["-pix_fmt:%d" % out_idx, "p010le" if ten else "yuv420p"]
        return args, gpu
    args = ["-c:%d" % out_idx, enc]
    if enc in ("libx264", "libx265"):
        args += ["-crf:%d" % out_idx, str(cfg["video_crf"]), "-preset:%d" % out_idx, cfg["video_preset"]]
    pix = s.get("pix_fmt") or ""
    if TEN_BIT.search(pix) and enc == "libx265":
        args += ["-pix_fmt:%d" % out_idx, "yuv420p10le"]
    elif enc in ("libx264", "libx265", "mpeg4"):
        args += ["-pix_fmt:%d" % out_idx, "yuv420p"]
    return args, enc


def audio_codec_args(s, out_idx, cfg, have):
    enc = cfg["audio_encoder"]
    if enc == "match":
        enc = AUDIO_MATCH.get(s.get("codec_name"), "aac")
    if have and enc not in have:
        enc = "aac"
    args = ["-c:%d" % out_idx, enc]
    ch = int(s.get("channels") or 2)
    if enc in ("aac", "ac3", "eac3", "libmp3lame", "libopus", "libvorbis"):
        src = int(fnum(s.get("bit_rate")) or 0)
        rate = src or 96000 * ch
        cap = {"ac3": 640000, "libmp3lame": 320000}.get(enc, 1536000)
        rate = max(64000, min(rate, cap))
        args += ["-b:%d" % out_idx, str(rate)]
    if enc == "libmp3lame" and ch > 2:
        args += ["-ac:%d" % out_idx, "2"]
    return args, enc


def plan_fix(path, out_path, info, check, cfg, escalate=False):
    """Pick the gentlest repair. Returns (plan dict, ffmpeg command or None).

    escalate=True is the second try, after a gentle fix did not help: every
    damaged audio or video stream is re-encoded, and bad timestamps re-encode
    the video at a constant frame rate (a copy keeps the broken timestamps)."""
    findings = probe_findings(info) + check["findings"]
    kinds = {f["kind"] for f in findings}
    plan = {"actions": [], "drop": [], "reencode": [], "why_not": None}
    if not (kinds & {"corrupt", "truncated", "timestamps", "broken_stream", "index", "unreadable"}):
        plan["why_not"] = "nothing to fix"
        return plan, None

    if "unreadable" in kinds:
        said = " ".join(info.get("warnings") or []) + " " + (info.get("error") or "")
        if re.search(r"moov atom not found", said, re.I):
            plan["why_not"] = ("this MP4/MOV lost its index (moov atom); ffmpeg cannot rebuild that. "
                               "untrunc with a good file from the same camera or encoder can")
            return plan, None
        plan["actions"].append("salvage remux, skipping damaged data")
        cmd = [cfg["ffmpeg"], "-nostdin", "-hide_banner", "-nostats", "-v", "warning", "-progress", "pipe:1", "-y",
               "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt+igndts",
               "-analyzeduration", "100M", "-probesize", "100M",
               "-i", path, "-map", "0:v?", "-map", "0:a?", "-map", "0:s?", "-c", "copy",
               "-max_muxing_queue_size", "9999", out_path]
        return plan, cmd

    streams = info["streams"]
    per = stream_counts(findings)
    drop = []
    if cfg["drop_broken_streams"]:
        for idx, c in per.items():
            if c.get("broken_stream"):
                drop.append(idx)
        # data streams (e.g. tmcd) often break remuxing and nobody plays them
        drop += [s["index"] for s in streams if s.get("codec_type") == "data" and s["index"] not in drop]
        # never drop the last video or the last audio stream
        for t in ("video", "audio"):
            have = [s["index"] for s in streams if s.get("codec_type") == t and is_av(s)]
            if have and all(i in drop for i in have):
                keep = have[0]
                drop.remove(keep)
    drop = sorted(set(drop))

    keep = [s for s in streams if s["index"] not in drop]
    out_index = {s["index"]: n for n, s in enumerate(keep)}

    reencode = []
    if cfg["reencode_damaged"]:
        for idx, c in per.items():
            if idx in drop:
                continue
            s = next((x for x in streams if x.get("index") == idx), None)
            need = int(cfg["min_errors"])
            if "truncated" in kinds:
                # the frame that was cut in half always shows up as corrupt
                need = max(need, int(cfg["truncation_errors"]) + 1)
            if escalate:
                need = 1
            if s and is_av(s) and c.get("corrupt", 0) >= need:
                reencode.append(idx)
    if escalate and "timestamps" in kinds:
        reencode += [s["index"] for s in streams if s.get("codec_type") == "video" and is_av(s)
                     and s["index"] not in drop and s["index"] not in reencode]
        # a container-level complaint we could not tie to a stream: no re-encode,
        # the remux below already rewrites the container.

    have = encoders(cfg) if reencode else set()
    codec_args = []
    for idx in sorted(reencode):
        s = next(x for x in streams if x.get("index") == idx)
        if s.get("codec_type") == "video":
            a, enc = video_codec_args(s, out_index[idx], cfg, have)
            if escalate and "timestamps" in kinds:
                a += ["-fps_mode:%d" % out_index[idx], "cfr"]
        else:
            a, enc = audio_codec_args(s, out_index[idx], cfg, have)
        codec_args += a
        plan["actions"].append("re-encode stream %d (%s) with %s" % (idx, s.get("codec_name"), enc))

    fflags = "+genpts+discardcorrupt" if "timestamps" in kinds or "truncated" in kinds or "index" in kinds else "+discardcorrupt"
    if "timestamps" in kinds:
        fflags += "+igndts"
        plan["actions"].append("regenerate timestamps" + (" (constant frame rate)" if escalate else ""))
    if drop:
        plan["actions"].append("drop broken or data streams %s" % ", ".join(map(str, drop)))
    if not reencode:
        plan["actions"].append("remux (copy every kept stream into a fresh container)")
    if "truncated" in kinds:
        plan["actions"].append("rewrite the index of a truncated file (the missing end stays missing)")

    cmd = [cfg["ffmpeg"], "-nostdin", "-hide_banner", "-nostats", "-v", "warning", "-progress", "pipe:1", "-y",
           "-err_detect", "ignore_err", "-fflags", fflags, "-i", path, "-map", "0"]
    for idx in drop:
        cmd += ["-map", "-0:%d" % idx]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-c", "copy"] + codec_args
    cmd += ["-avoid_negative_ts", "make_zero", "-max_muxing_queue_size", "9999"]
    if out_path.lower().endswith((".mp4", ".m4v", ".mov")):
        cmd += ["-movflags", "+faststart"]
    cmd += [out_path]
    plan["drop"] = drop
    plan["reencode"] = sorted(reencode)
    return plan, cmd


# --------------------------------------------------------------------------
# The whole run
# --------------------------------------------------------------------------

def brief(info):
    return {
        "container": info["format"].get("format_name"),
        "duration": media_duration(info),
        "size": int(info["format"].get("size") or 0) or None,
        "streams": [{"index": s.get("index"), "type": s.get("codec_type"), "codec": s.get("codec_name"),
                     "lang": (s.get("tags") or {}).get("language")} for s in info["streams"]],
    }


def make_progress(lo, hi):
    def cb(f):
        if Log.quiet:
            return
        print(("%.1f" if Log.bare_progress else "progress: %.1f") % (100 * (lo + (hi - lo) * max(0.0, min(f, 1.0)))), flush=True)
    return cb


def examine(path, cfg, progress=None):
    info = probe(path, cfg)
    check = decode_check(path, info, cfg, progress) if info["ok"] else {
        "mode": cfg["check"], "seconds": 0, "duration": None, "decoded": None,
        "findings": [], "serious": 0, "samples": []}
    findings = probe_findings(info) + check["findings"]
    return info, check, findings


def run(path, out_path, cfg, report_path=None):
    Log.say("checking", path, "(%s decode)" % cfg["check"])
    st = os.stat(path)
    report = {"tool": "media-doctor", "version": VERSION, "path": path, "size": st.st_size,
              "mtime": int(st.st_mtime), "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "status": "clean"}
    info, check, findings = examine(path, cfg, make_progress(0.0, 0.45 if cfg["fix"] else 1.0))
    report.update({"probe": brief(info), "check": {k: check.get(k) for k in ("mode", "seconds", "decoded", "decoder", "gpu_failed")},
                   "findings": findings, "samples": check["samples"]})
    for f in findings:
        Log.say("found", f["kind"], "in stream %s" % f["stream"] if f["stream"] is not None else "in container",
                "x%d" % f["count"], f.get("detail") or "")
    serious = [f for f in findings if f["kind"] in SERIOUS + ("index", "unreadable")]
    if not serious:
        Log.say("clean: no problems found")
        return finish(report, report_path)

    if not cfg["fix"]:
        report["status"] = "issues_found"
        Log.say("report only: not changing the file")
        return finish(report, report_path)

    root, ext = os.path.splitext(out_path)
    before = sum(f["count"] for f in findings if f["kind"] in SERIOUS)
    report["attempts"] = []
    best = None   # (problems left, tmp path)
    tries = [False, True] if cfg["reencode_damaged"] else [False]
    last_cmd = None
    for n, escalate in enumerate(tries):
        plan, cmd = plan_fix(path, out_path, info, check, cfg, escalate=escalate)
        if not cmd:
            if n == 0:
                report["plan"] = plan
                report["status"] = "unfixable"
                Log.say("cannot fix:", plan["why_not"])
                return finish(report, report_path)
            break
        if last_cmd and cmd[:-1] == last_cmd[:-1]:
            break   # the stronger try would be the same command
        last_cmd = cmd
        tmp = "%s.media-doctor-%d%s" % (root, n + 1, ext)
        cmd[-1] = tmp
        Log.say("fix %d:" % (n + 1), "; ".join(plan["actions"]))
        attempt = {"plan": plan, "command": cmd}
        report["attempts"].append(attempt)
        ok, left, why = try_fix(cmd, tmp, info, check, cfg, before, attempt)
        if not ok and any(c.endswith("_nvenc") for c in cmd):
            # the GPU could not take it (busy, odd format): same fix on the CPU
            Log.say("GPU encode failed, trying on the CPU:", why)
            _rm(tmp)
            plan, cmd = plan_fix(path, out_path, info, check, dict(cfg, video_hwaccel="none"), escalate=escalate)
            cmd[-1] = tmp
            last_cmd = cmd
            attempt = {"plan": plan, "command": cmd, "gpu_failed": why}
            report["attempts"].append(attempt)
            ok, left, why = try_fix(cmd, tmp, info, check, cfg, before, attempt)
        if not ok:
            Log.say("fix %d not kept:" % (n + 1), why)
            _rm(tmp)
            continue
        if best is None or left < best[0]:
            if best:
                _rm(best[1])
            best = (left, tmp)
        else:
            _rm(tmp)
        if left == 0:
            break
        Log.say("fix %d left %d problems, trying harder" % (n + 1, left))

    if not best:
        report["status"] = "fix_failed"
        report["why_rejected"] = report["attempts"][-1].get("why_rejected") if report["attempts"] else None
        Log.say("kept the original file")
        return finish(report, report_path)
    report["status"] = "fixed" if best[0] == 0 else "improved"
    os.replace(best[1], out_path)
    Log.say(report["status"] + ":", out_path)
    return finish(report, report_path)


def try_fix(cmd, tmp, info, check, cfg, before, attempt):
    """Run one fix and check its result. Returns (kept, problems left, why not)."""
    err_lines = []

    def keep_line(line):
        if len(err_lines) < 40 and line.strip():
            err_lines.append(line.rstrip()[:300])
    duration = media_duration(info) or check.get("decoded") or 0
    rc, _ = run_ffmpeg(cmd, duration, keep_line, make_progress(0.45, 0.75), cfg.get("max_ffmpeg_mb"))
    if rc != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
        attempt["errors"] = err_lines
        attempt["why_rejected"] = "ffmpeg failed (exit %s): %s" % (rc, err_lines[-1] if err_lines else "")
        return False, None, attempt["why_rejected"]
    if not cfg["verify"]:
        return True, 0, None
    Log.say("checking the fixed file")
    # the CPU sees damage the GPU hides, and this decides what is kept
    vinfo, vcheck, vfindings = examine(tmp, dict(cfg, hwaccel="none"), make_progress(0.75, 1.0))
    after = sum(f["count"] for f in vfindings if f["kind"] in SERIOUS)
    # A fix that loses a lot of length cut out content: refuse it.
    ref = check.get("decoded") or media_duration(info) or 0
    got = vcheck.get("decoded") or media_duration(vinfo) or 0
    attempt["verify"] = {"errors_before": before, "errors_after": after,
                         "duration_before": ref, "duration_after": got, "findings": vfindings}
    bad = None
    if not vinfo["ok"]:
        bad = "the fixed file cannot be read"
    elif ref and got < ref * float(cfg["min_duration_ratio"]) and ref - got > 2:
        bad = "the fixed file is shorter (%.1fs, was %.1fs)" % (got, ref)
    elif not any(is_av(s) for s in vinfo["streams"]):
        bad = "the fixed file has no audio or video"
    elif after > 0 and after >= before:
        bad = "the fixed file is no better (%d problems, was %d)" % (after, before)
    if bad:
        attempt["why_rejected"] = bad
        return False, after, bad
    return True, after, None



def _rm(p):
    try:
        os.remove(p)
    except OSError:
        pass


def finish(report, report_path):
    if report_path:
        d = os.path.dirname(report_path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = report_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(report, f, indent=1)
        os.replace(tmp, report_path)
    return report


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def load_cfg(args):
    cfg = dict(DEFAULTS)
    if getattr(args, "settings", None):
        cfg.update(json.loads(args.settings))
    for key in ("ffmpeg", "ffprobe", "check"):
        v = getattr(args, key, None)
        if v:
            cfg[key] = v
    if getattr(args, "report_only", False):
        cfg["fix"] = False
    return cfg


def main(argv=None):
    signal.signal(signal.SIGTERM, _stop_children)
    ap = argparse.ArgumentParser(description="Find and fix broken media files.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "run"):
        p = sub.add_parser(name)
        p.add_argument("input")
        p.add_argument("--check", choices=["full", "quick"])
        p.add_argument("--ffmpeg")
        p.add_argument("--ffprobe")
        p.add_argument("--settings", help="JSON object of settings (see DEFAULTS)")
        p.add_argument("--report", help="write the JSON report here")
        if name == "run":
            p.add_argument("--output", required=True, help="where a fixed file goes (only written if fixed)")
            p.add_argument("--report-only", action="store_true")
            p.add_argument("--bare-progress", action="store_true",
                           help="print progress as bare numbers (what Unmanic reads)")
            p.add_argument("--fail-unfixable", action="store_true",
                           help="exit 3 when the file is damaged and could not be fixed")
    args = ap.parse_args(argv)
    cfg = load_cfg(args)
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(cfg[tool]):
            print("media-doctor: cannot find %s (set it in the settings)" % cfg[tool], file=sys.stderr)
            return 2
    if not os.path.isfile(args.input):
        print("media-doctor: no such file: %s" % args.input, file=sys.stderr)
        return 2
    if args.cmd == "check":
        info, check, findings = examine(args.input, cfg)
        report = {"path": args.input, "probe": brief(info), "check": check, "findings": findings}
        finish(report, args.report)
        print(json.dumps(report, indent=1))
        return 1 if any(f["kind"] in SERIOUS + ("index", "unreadable") for f in findings) else 0
    Log.bare_progress = args.bare_progress
    report = run(args.input, args.output, cfg, args.report)
    if args.fail_unfixable and report["status"] in ("unfixable", "fix_failed"):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
