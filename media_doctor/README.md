# Media Doctor (Unmanic plugin)

Finds damaged media files and repairs what it can. It probes each file with
ffprobe, then decodes it to nowhere (`ffmpeg -f null -`), which is the same
work a player does, so it sees what a viewer would: corrupt frames, broken
streams, bad timestamps and files that end early. Then it tries the gentlest
fix, checks the result the same way, and keeps it only if it is better.

## Install

1. Download `media_doctor.zip`.
2. Upload it to Unmanic (tested against Unmanic 0.4.1):
   `curl -F fileName=@media_doctor.zip http://UNRAID:8888/unmanic/api/v2/upload/plugin/file`
   (newer Unmanic UIs also offer installing a plugin zip from the Plugins page).
3. Add **Media Doctor** to a library's plugin flow: the library scan, the
   worker (put it **first** so later plugins get the repaired file) and the
   post-processor (it remembers results there).
4. Start with **Report only** if you want to see what it finds before it
   changes anything. Reports land in
   `appdata/unmanic/.unmanic/userdata/media_doctor/reports/` and
   `history.jsonl`.

It needs nothing beyond the ffmpeg and ffprobe in Unmanic's image.

## What it finds and what it does

| Found | How | Fix tried |
|---|---|---|
| unreadable file | ffprobe fails | salvage remux skipping bad data; an MP4/MOV without its `moov` index is reported unfixable |
| broken stream | no codec, no size, no channels, "could not find codec parameters" | drop that stream (never the last video or audio) |
| corrupt data | decoder errors, tied to a stream | re-encode only the damaged streams, copy the rest |
| bad timestamps | non-monotonic DTS, missing PTS | remux with regenerated timestamps; if that is not enough, re-encode the video at a constant frame rate |
| truncated | decoding stops well before the stated length, "ended prematurely" | remux so the index matches what is there (the lost end stays lost) |

A fix is kept only if the fixed file reads, still has audio or video, is not
shorter than what could be decoded before, and has fewer problems. Otherwise
the original stays. With **Mark the task failed** on, files that could not be
fixed show as failed in Unmanic's history.

## Settings

- **Library scan**: *Probe only* (instant), *Quick* (default: probe plus five
  12-second decodes spread over the file), or *Queue every unchecked file*
  (every file gets a full decode in a worker; slow on a big library, but it
  is the real "watch everything" pass).
- **Worker check**: *Full decode* (default) or *Quick*.
- **Decode on**: *NVIDIA GPU, CPU as backup* (default) or *CPU only*. The GPU
  (NVDEC, `-hwaccel cuda`) does the decode check; the CPU takes over when the
  GPU cannot decode a file (AV1, 10-bit H.264, 4:2:2, no GPU in the
  container), and every file the GPU flags is decoded again on the CPU so the
  fix is planned from exact counts. A fixed file is always verified on the
  CPU. The container needs the NVIDIA runtime (`--runtime=nvidia`,
  `NVIDIA_DRIVER_CAPABILITIES` including `video`).
- **Paths to skip** (default `_original, _broken`): a plain name skips any
  folder or file of that name anywhere in the path; a pattern with `*` or `/`
  is matched against the whole path (`*/Extras/*`, `/library/movie/`). Case
  does not matter. Skipped files are never queued or changed.
- Re-encode choices: encoder (match the source by default), CRF, preset,
  audio encoder, container for fixed files.
- **Overseer URL and token** (e.g. `http://overseer:8099`; Unmanic must share a
  Docker network with Overseer): each result goes to Overseer's `/api/ingest`
  as `import:unmanic` (make a token with
  `docker exec overseer /overseer token add unmanic ingest`).

Results are remembered by path, size and modified time, so a file is checked
again only when it changes. To check everything again, delete
`userdata/media_doctor/checked.db`.

## Without Unmanic

`lib/doctor.py` uses only Python's standard library:

```
python3 lib/doctor.py check movie.mkv                     # report, exit 1 if damaged
python3 lib/doctor.py run movie.mkv --output fixed.mkv --report r.json
python3 lib/doctor.py run movie.mkv --output fixed.mkv --check quick --report-only
```

## Tests

`python3 -m unittest discover -s tests -v` builds small files, breaks them
(scribbled bytes, cut files, MP4 without its index, shifted timestamps) and
checks each is found and fixed or refused. Needs ffmpeg with libx264.

## Limits

- Re-encoding video is slow and loses a little quality; raise "decode errors
  before re-encode" if a few glitches are acceptable.
- HDR metadata is not carried over when video is re-encoded.
- A quick check samples the file and can miss damage between the samples.
- The GPU decoder hides damage inside a frame (bad slice data) instead of
  reporting it, so a GPU check can pass a file the CPU would flag. Container,
  timestamp, truncation and audio problems are still found. Use *CPU only*
  for the most thorough pass.
