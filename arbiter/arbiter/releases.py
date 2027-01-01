"""Reading Sonarr/Radarr interactive search results: which audio a release
claims, and which one to take. Pure functions, no network."""
import re

from .tracks import claims_dual, norm_lang

WANT = ("eng", "jpn")
# "English Dub", "Eng Dubbed", or a bare "Dubbed"/"Dub" tag
_DUB_RE = re.compile(r"(?i)(?<![a-z])(dub|dubbed)(?![a-z])")
_ENG_RE = re.compile(r"(?i)(?<![a-z])(english|eng)[ ._-]*(dub|dubbed|audio)(?![a-z])")
# a second copy lives outside Sonarr, so "not an upgrade" reasons do not apply to it
_SEASON_RE = re.compile(r"(?i)(?<![a-z])(?:season[ ._-]*|s(?=\d{1,2}[ ._-]*e\d))(\d{1,2})(?!\d)")
_IGNORABLE = ("existing file", "custom formats")


def release_langs(r):
    out = set()
    for lang in r.get("languages") or []:
        code = norm_lang((lang.get("name") or "").lower())
        if code not in ("und", "unknown", "original"):
            out.add(code)
    return out


def format_names(r):
    return {(f.get("name") or "").lower() for f in r.get("customFormats") or []}


def claim(r):
    """'dual', 'eng', 'jpn' or None (can't tell, or another language)."""
    title, langs = r.get("title") or "", release_langs(r)
    # "DUAL" is often Portuguese or Italian plus Japanese: believe the listed languages first
    if langs - set(WANT) and "eng" not in langs:
        return None
    if claims_dual(title) or set(WANT) <= langs or "anime dual audio" in format_names(r):
        return "dual"
    if _ENG_RE.search(title) or (langs == {"eng"}) or (_DUB_RE.search(title) and langs <= {"eng"}):
        return "eng" if langs <= {"eng", "jpn"} else None
    if langs == {"jpn"} and not _DUB_RE.search(title):
        return "jpn"
    return None


def resolution(r):
    return (((r.get("quality") or {}).get("quality") or {}).get("resolution")) or 0


def covers(r, item):
    """Is this result for this episode or movie (a season pack counts)?"""
    if item["app"] == "radarr":
        mid = r.get("mappedMovieId")
        return mid in (None, item["arr_id"])
    if r.get("mappedSeriesId") != item["series_id"] or r.get("mappedSeasonNumber") != item["season"]:
        return False
    # Sonarr sometimes reads "Season 3 Episode 01" as S01E01: a title naming another season is not it
    named = {int(n) for n in _SEASON_RE.findall(r.get("title") or "")}
    if named and item["season"] not in named:
        return False
    return bool(r.get("fullSeason")) or item["episode"] in (r.get("mappedEpisodeNumbers") or [])


def usable(r, blocked_formats, bad_titles, max_resolution):
    return (r.get("protocol") == "usenet" and r.get("title") not in bad_titles
            and resolution(r) <= max_resolution and not (format_names(r) & blocked_formats))


def approved(r):
    """Sonarr/Radarr themselves would grab it as an upgrade."""
    return not r.get("rejected") and not r.get("temporarilyRejected")


def acceptable_second(r):
    """Fine as a second copy: every reason against it is about the file already there."""
    reasons = [str(x).lower() for x in r.get("rejections") or []]
    return all(x.startswith(_IGNORABLE) for x in reasons) and not r.get("temporarilyRejected")


def per_episode(r):
    """A release's size for one episode (a pack's size is shared out)."""
    episodes = len(r.get("mappedEpisodeNumbers") or []) or (12 if r.get("fullSeason") else 1)
    return (r.get("size") or 0) / episodes


def pick_dual(results, item, min_size_ratio=0.0, **limits):
    floor = item.get("resolution") or 0
    smallest = (item.get("size") or 0) * min_size_ratio
    good = [r for r in results if claim(r) == "dual" and approved(r) and covers(r, item)
            and resolution(r) >= floor and per_episode(r) >= smallest and usable(r, **limits)]
    # one that also lists English beats a bare "DUAL" in the name
    return min(good, key=lambda r: ("eng" not in release_langs(r), r.get("releaseWeight") or 0), default=None)


def pick_single(results, item, lang, max_bytes, **limits):
    """The best one-language copy: for English one that says Dub, then highest resolution, then smallest."""
    good = []
    for r in results:
        if claim(r) != lang or not acceptable_second(r) or not covers(r, item) or not usable(r, **limits):
            continue
        if per_episode(r) > max_bytes or not r.get("downloadUrl"):
            continue
        good.append(r)
    return min(good, key=lambda r: (lang == "eng" and not _DUB_RE.search(r.get("title") or ""),
                                    -resolution(r), r.get("size") or 0), default=None)
