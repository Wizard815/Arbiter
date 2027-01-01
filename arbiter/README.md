# Arbiter (service)

A small always-on service that keeps the media library healthy and Unmanic
inside its limits. One profile file (`data/profile.toml`, see
`profile.example.toml`) says what it watches and every limit it keeps.

| Part | What it does |
|---|---|
| **Governor** (every 10 s) | Reads whole-server CPU (`/proc/stat`), GPU load and VRAM (`nvidia-smi`). Keeps Unmanic at or under `max_workers` slots. Over a limit: removes idle slots so no new task starts, then pauses the newest worker (one per 30 s); if VRAM stays over for 3 minutes with its workers paused, terminates the newest paused one (pausing keeps VRAM) and queues that file again later. When every reading is 10 points under its limit for a minute, it resumes the workers it paused, then adds slots back one at a time. Pauses you make by hand are left alone. |
| **Scanner** | Walks the libraries and quick-checks each file with Media Doctor's checks (ffprobe + five short decodes), only while the governor says there is room. Damaged files are sent once to Unmanic's repair library (Media Doctor does a full decode and fixes what it can); still damaged afterwards means "needs a redownload". Each day `deep_checks_per_day` healthy files also get a full Media Doctor decode, so the whole library is fully checked over time. Files are checked again after `recheck_days` or when they change. `_original` and `_broken` are skipped. |
| **Auditor** (every 6 h) | Sonarr series and Radarr movies are classed anime / cartoon / live action and must sit in that class's root folder. Class comes from a per-title override in the profile, then a class tag you added (tags that the apps' own auto-tagging adds because of the folder do not count), then genres plus original language (Japanese animation is anime). Also: files much shorter than the runtime the app expects, Seerr requests approved but never sent or failed, Seerr without a default server, and each app's own health errors. `action = "report"` only reports; `"fix"` has Sonarr/Radarr move misplaced titles (files move), at most `max_moves_per_run` per run. |
| **Transcode** | Files in an old codec (`[transcode] codecs`, h264 by default), and Dolby Vision files when `dolby_vision = true`, are queued to their own Unmanic library (`[transcode.libraries]`), whose video_transcoder makes HEVC. At most `max_pending` wait at once and `max_per_day` a day; a file still in that codec after `retry_days` is sent again. |
| **Redownload** | A file still damaged after Media Doctor's repair gets a full decode; if that confirms it, the file is copied to `keep_root` (needs `compose.dualaudio.yaml`), then Sonarr/Radarr delete it and search again (`max_per_day`). Bad timestamps alone never delete a file. Untracked copies are only reported. |
| **Tracks** | From the same ffprobe: Dolby Vision, audio languages and English subtitles (embedded and `Name.en.srt`/`Name.en.forced.srt` sidecars). Findings: `dolby_vision`; `fake_dual` (name claims dual audio but no English or no original-language track, the dual-audio-guard rules, only under `dual_roots`); `forced_only_subs` (foreign audio and the only English subtitles are forced/signs); `sub_wrongly_forced` (an embedded English track flagged forced that has full dialogue, so Plex treats it as forced); `sub_looks_forced` (an English sidecar with signs-track line counts saved as the full one). Open findings are looked at again daily. |
| **Anime audio** (every 30 min, off by default) | Anime without both Japanese and English audio: search, replace with dual audio, or keep a second copy. See below. |
| **Status page** | `http://SERVER:8116/` (JSON at `/status` and `/findings`). |

## Anime audio

`[dualaudio]` in the profile. Scope: titles in the anime root folder whose original language is Japanese. Languages come from Sonarr/Radarr's own reading of each file.

1. A dual-audio release that Sonarr/Radarr approve, at the same resolution or higher and at least half the old file's size (`min_size_ratio`), is grabbed through them and replaces the file.
2. If there is none, Arbiter downloads only the missing language (English first) in the SABnzbd category `arbiter-anime`, checks it with ffprobe, and puts it in `Anime-Second`. Plex shows it as another version of the same episode.
3. It keeps looking. When the main file has both languages, the second copy goes to the recycle folder for 14 days.

Unmonitored episodes are never searched. Specials are skipped.

Episodes are searched one at a time. `season_search = true` also looks for season packs, but for anime one season search can run past 10 minutes and use hundreds of indexer requests.

To try it on a few episodes first, set `only = ["Title S01E03", "Other title"]`. Nothing else is searched.

**Old files are kept until the new one is checked.** Before Sonarr or Radarr grabs a dual release for Arbiter, Arbiter copies every file it could replace. It then reads the new file's tracks. Unless the new file has both English and Japanese, keeps the English subtitles and runs the same length, it deletes the new file, puts the old one back, rescans and sets the old quality label again. This also catches the file Sonarr grabs by itself when Arbiter's pick fails. Otherwise the old copy stays in the recycle folder for 14 days. If it cannot make the copy, it does not grab. This covers Arbiter's own grabs only, not upgrades Sonarr or Radarr pick by themselves.

**What goes wrong**

- Plex's "Play Version" list does not say which version is English. Check the audio menu after picking one.
- Plex may start either version by itself.
- Watched state is shared by both versions.
- A release named English can still be wrong. Arbiter rejects a file without the audio track it claimed, a wrong length, or a Japanese copy without English subtitles. It cannot hear a track that is tagged wrong.
- Second copies are not repaired, re-encoded or given subtitles by Unmanic or Bazarr.

**Turn it on**

1. Make the folders `Media/Anime-Second/shows`, `Media/Anime-Second/movies` and `_anime-second-recycle` (owner nobody:users).
2. SABnzbd: add the category `arbiter-anime`, with no script.
3. Recreate the container with the add-on file, which mounts the two folders and the writable anime libraries:
   `docker compose -f arbiter/compose.yaml -f arbiter/compose.dualaudio.yaml up -d` (add `-f arbiter/compose.override.yaml` if you have one). Pass the add-on file on every later `up`, or the mounts go away.
4. Set `enabled = true`, `mode = "report"`, restart, and read the counts on the status page. `docker exec arbiter python -m arbiter --audio-report` prints the list.
5. Set `mode = "preview"` for a day and read the "would grab" lines.
6. Plex: add `/media/Anime-Second/shows` to Anime-Shows and `/media/Anime-Second/movies` to Anime-Movies.
7. Set `mode = "fetch"`.

To stop it, set `enabled = false`. To undo, remove the two Plex folders; the main files are only ever changed by Sonarr/Radarr.

## Run

```
cp arbiter/profile.example.toml data/profile.toml   # then edit
docker compose -f arbiter/compose.yaml up -d --build
docker compose -f arbiter/compose.yaml run --rm --no-deps arbiter python -m arbiter --audit-once
```

The code is mounted from the repo (`arbiter/arbiter`, `media_doctor/lib/doctor.py`),
so an update is `git pull && docker restart arbiter`; rebuild only when the
Dockerfile changes. Host-only settings (memory cap, Unraid labels) go in an
untracked `arbiter/compose.override.yaml`; pass it with a second `-f`.

The compose file mounts the libraries read only at the paths Unmanic uses,
reads API keys from the apps' own config files (read only), joins `plexnet`
(Unmanic) and `ai_net`, and uses the NVIDIA runtime only so `nvidia-smi` can
read the GPU.

## Tests

`cd arbiter && python3 -m unittest discover -s tests -v` (governor decisions,
classification, auto-tag handling, runtimes, track checks; no network).
