"""What is inside a file besides the picture: Dolby Vision, audio languages and
English subtitles. Pure functions over ffprobe's stream list, so they are easy
to test and the scanner can call them on the probe it already made.

The dual-audio rules come from the user's dual-audio-guard (dualguard.py, the
same code the SABnzbd gate and the Sonarr/Radarr import hook run). It is
mounted read only at /dualguard; if it is missing a copy of its two helpers
below keeps the same behaviour.

Checks (each becomes a finding with key "tracks:<path>"):
  dolby_vision      the video carries Dolby Vision (listed so it can be sent
                    to HEVC; transcode.dolby_vision does the sending).
  fake_dual         name claims dual audio but there is no English track, or
                    no original-language one (dualguard's verdict).
  forced_only_subs  no English audio, and the only English subtitles are
                    forced/signs tracks: watching it gives almost no text.
  sub_wrongly_forced an embedded English track flagged forced that has full
                    dialogue (a line count like a normal subtitle). Plex
                    treats it as forced, so it shows only when it wants to.
                    Fix: clear the flag (mkvpropedit, in place).
  sub_looks_forced  an English subtitle that is NOT marked forced has so few
                    lines for the runtime that it is really a forced/signs
                    track saved as a full one (Plex then picks it as the
                    normal English subtitle).
"""
import glob
import os
import re
import sys

for _p in ("/dualguard", os.environ.get("DUALGUARD_DIR", "")):
    if _p and os.path.isdir(_p) and _p not in sys.path:
        sys.path.append(_p)
try:
    import dualguard as _dg
    claims_dual, norm_lang = _dg.claims_dual, _dg.norm_lang
    DUALGUARD = True
except Exception:  # same rules, trimmed copy
    DUALGUARD = False
    _DUAL_RE = re.compile(
        r"dual[ ._-]?(audio)|[(\[]dual[)\]]|\b(JA|ZH|KO)(?= ?\+ ?.*?\b(EN))|\b(EN)(?= ?\+ ?.*?\b(JA|ZH|KO))"
        r"|\b(Japanese|Chinese|Korean) ?[ ._\+&-] ?\b(English)|\b(English) ?[ ._\+&-] ?\b(Japanese|Chinese|Korean)"
        r"|\b(\d{3,4}(p|i)|4K|U(ltra)?HD)\b.*\b(DUAL)\b(?!.*\(|\))", re.I)
    _MAP = {"en": "eng", "eng": "eng", "english": "eng", "ja": "jpn", "jp": "jpn", "jpn": "jpn",
            "japanese": "jpn", "zh": "chi", "chi": "chi", "zho": "chi", "chinese": "chi", "cmn": "chi",
            "yue": "chi", "ko": "kor", "kor": "kor", "korean": "kor"}

    def claims_dual(name):
        return bool(name and _DUAL_RE.search(name))

    def norm_lang(lang, title=""):
        l = (lang or "").strip().lower().split("-")[0]
        if l in ("", "und", "unk", "mis", "mul", "zxx"):
            t = (title or "").lower()
            for word, code in (("english", "eng"), ("japanese", "jpn"), ("chinese", "chi"), ("korean", "kor")):
                if word in t:
                    return code
            return "und"
        return _MAP.get(l, l)

SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
FORCED_WORDS = ("forced", "sign", "song", "s&s")
# a full subtitle has dialogue all the way through: anything under this many
# lines per minute (or 40 lines in all) is a signs/forced track
MIN_LINES_PER_MIN = 2.0
MIN_LINES = 40


def dolby_vision(streams):
    """(True, profile) when the main video stream carries Dolby Vision."""
    for s in streams or []:
        if s.get("codec_type") != "video" or (s.get("disposition") or {}).get("attached_pic"):
            continue
        tag = (s.get("codec_tag_string") or "").lower()
        for sd in s.get("side_data_list") or []:
            if "dovi" in (sd.get("side_data_type") or "").lower():
                return True, sd.get("dv_profile")
        if tag in ("dvh1", "dvhe", "dav1"):
            return True, None
        return False, None
    return False, None


def _is_forced(disposition, title):
    t = (title or "").lower()
    return bool((disposition or {}).get("forced")) or any(w in t for w in FORCED_WORDS)


def embedded(streams):
    """audio [(lang, title)], subs [(lang, forced, title, index, flagged)] from ffprobe streams.
    flagged = the container's forced flag is set (forced may also come from the title)."""
    audio, subs = [], []
    for s in streams or []:
        tags = s.get("tags") or {}
        title = tags.get("title", "")
        lang = norm_lang(tags.get("language", "und"), title)
        if s.get("codec_type") == "audio":
            audio.append((lang, title))
        elif s.get("codec_type") == "subtitle":
            subs.append((lang, _is_forced(s.get("disposition"), title), title, s.get("index"),
                         bool((s.get("disposition") or {}).get("forced"))))
    return audio, subs


def needs_counts(streams):
    """Embedded English tracks flagged forced: their packet counts tell real
    signs tracks from full subtitles that carry the wrong flag."""
    return [i for l, f, t, i, flagged in embedded(streams)[1] if l == "eng" and flagged]


def _too_short(n, minutes):
    return n < max(MIN_LINES, MIN_LINES_PER_MIN * minutes)


def count_lines(path):
    """Dialogue lines in a text subtitle, None for image/unknown formats."""
    ext = os.path.splitext(path)[1].lower()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(8 * 1024 * 1024)
    except OSError:
        return None
    if ext in (".srt", ".vtt"):
        return text.count("-->")
    if ext in (".ass", ".ssa"):
        return sum(1 for l in text.splitlines() if l.startswith("Dialogue:"))
    return None


def sidecars(video):
    """External subtitles next to the video: [(path, lang, forced)].
    Plex/Bazarr naming: Name.en.srt, Name.en.forced.srt, Name.eng.hi.srt ..."""
    stem = os.path.splitext(video)[0]
    out = []
    for p in glob.glob(glob.escape(stem) + ".*"):
        if not p.lower().endswith(SUB_EXTS):
            continue
        parts = [x.lower() for x in os.path.basename(p)[len(os.path.basename(stem)):].split(".") if x]
        flags = parts[:-1]  # drop the extension
        forced = any(f in ("forced", "signs", "foreign") for f in flags)
        lang = "und"
        for f in flags:
            n = norm_lang(f)
            if n != "und" and f not in ("forced", "hi", "sdh", "cc", "default", "signs", "foreign"):
                lang = n
                break
        out.append((p, lang, forced))
    return out


def inspect(path, streams, duration=None, packets=None, dual=True):
    """-> (summary dict to store, [(kind, detail)] problems). dual=False skips the
    dual-audio check (it only applies to anime, like the SAB gate and arr hook)."""
    dv, dv_profile = dolby_vision(streams)
    audio, subs = embedded(streams)
    side = sidecars(path)
    alangs = [l for l, _ in audio]
    minutes = (float(duration) / 60.0) if duration else None
    problems = []
    if dv:
        problems.append(("dolby_vision", "Dolby Vision%s video" % (" profile %s" % dv_profile if dv_profile else "")))

    # 1. dual audio claim, the same verdict dualguard gives
    name = os.path.basename(path)
    if dual and claims_dual(name) and alangs and not ("und" in alangs and len(alangs) >= 2):
        has_eng = "eng" in alangs
        has_other = any(l not in ("eng", "und") for l in alangs)
        if not (has_eng and has_other):
            problems.append(("fake_dual", "named dual audio but audio=%s%s" % (
                "/".join(alangs), " (no English)" if not has_eng else " (no original-language track)")))

    # 2. English subtitles: full vs forced
    eng_full, eng_forced, short, wrong = [], [], [], []
    packets = packets or {}
    for lang, forced, title, index, flagged in subs:
        if lang != "eng":
            continue
        label = "embedded #%s" % index + (" '%s'" % title if title else "")
        n = packets.get(index)
        title_says_forced = forced and not flagged or any(w in (title or "").lower() for w in FORCED_WORDS)
        if flagged and not title_says_forced and n is not None and minutes and minutes >= 10 \
                and not _too_short(n, minutes):
            wrong.append("%s has %d lines for %d min" % (label, n, minutes))
            eng_full.append(label)
        else:
            (eng_forced if forced else eng_full).append(label)
    for p, lang, forced in side:
        if lang not in ("eng", "und"):
            continue
        label = os.path.basename(p)
        if forced:
            eng_forced.append(label)
            continue
        n = count_lines(p)
        if n is not None and minutes and minutes >= 10 and _too_short(n, minutes):
            short.append("%s has %d lines for %d min" % (label, n, minutes))
            eng_forced.append(label)
        elif lang == "eng":
            eng_full.append(label)
    foreign_audio = bool(alangs) and "eng" not in alangs and any(l != "und" for l in alangs)
    if wrong:
        problems.append(("sub_wrongly_forced", "; ".join(wrong) + " but is flagged forced - a full English "
                         "subtitle Plex treats as forced", ))
    if short:
        problems.append(("sub_looks_forced", "; ".join(short) + " - a signs/forced track saved as the full "
                         "English subtitle"))
    if foreign_audio and eng_forced and not eng_full:
        problems.append(("forced_only_subs", "audio=%s and the only English subtitles are forced/signs: %s"
                         % ("/".join(alangs), ", ".join(eng_forced))))

    summary = {"dv": dv, "dv_profile": dv_profile, "audio": alangs,
               "subs_full": eng_full, "subs_forced": eng_forced,
               "wrongly_forced": [int(w.split("#")[1].split()[0]) for w in wrong]}
    return summary, problems
