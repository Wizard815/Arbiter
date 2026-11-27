
**<span style="color:#56adda">0.1.2</span>**
- No longer reports image subtitles (PGS) or font attachments as broken streams
- Quick checks ignore the reference errors every decoder prints right after a seek
- Reports a video file with no audio track (`no_audio`)

**<span style="color:#56adda">0.1.1</span>**
- Paths to skip: plain folder names or whole-path globs, default
  `_original, _broken`, checked by the library scan and the worker
- Overseer example URL uses port 8099

**<span style="color:#56adda">0.1.0</span>**
- First version: ffprobe screen, quick or full decode check, remux, timestamp
  repair, broken-stream drop, damaged-stream re-encode, verify before keeping,
  results remembered per file, optional Overseer report
