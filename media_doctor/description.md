Media Doctor checks your media the way a player would and repairs what it can.

**What it finds**
- files ffprobe cannot read, streams with no codec, size or channels
- corrupt video or audio data (decode errors, damaged frames)
- bad timestamps (non-monotonic DTS, missing PTS)
- truncated files (the file ends before its index says it should)

**What it does about it**, gentlest first, and only if the result checks out better:
1. remux into a fresh container (fixes indexes and truncated files)
2. regenerate timestamps
3. drop streams that cannot be decoded at all (never the last video or audio)
4. re-encode only the damaged streams, the rest is copied
5. if a gentle fix is not enough: re-encode the damaged video at a constant frame rate

The original file is kept whenever a fix is no better. An MP4/MOV whose index
(moov atom) is missing cannot be fixed by ffmpeg, and is reported as unfixable.

**Library scan**: Quick (default) probes each file and decodes a few short
pieces. Choose "Queue every unchecked file" for a full decode of the whole
library. Results are remembered, so unchanged files are not checked again.

Put Media Doctor **first** in the worker flow, so the other plugins get the
repaired file.
