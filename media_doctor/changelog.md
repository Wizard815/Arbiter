
**<span style="color:#56adda">0.1.5</span>**
- Re-encodes on the NVIDIA GPU (NVENC) with the CPU as backup: setting *Re-encode video on*, default GPU
- A fix the GPU cannot encode is run again on the CPU

**<span style="color:#56adda">0.1.4</span>**
- Decode check on the NVIDIA GPU (NVDEC) with the CPU as backup: setting *Decode on*, default GPU
- Codecs the GPU cannot decode (AV1, 10-bit H.264, 4:2:2) and GPU errors fall back to the CPU
- Damage the GPU finds (corrupt or broken streams) is decoded again on the CPU; cut files and timestamp problems are not; fixed files are always verified on the CPU
- Reports say which decoder was used (`check.decoder`)
- A full check no longer calls a file cut off when its subtitles run past the picture and the audio/video streams do not record their own length
- A still picture stored as a plain video stream (mjpeg, not marked cover art) is left out of the decode: it held progress at 0 and made the file look cut off, and it kept the file off the GPU

**<span style="color:#56adda">0.1.3</span>**
- Quick check no longer calls a file cut off when it has cover art, a subtitle track longer than the video, or a short commentary track
- Quick checks ignore "non monotonically increasing dts" right after a seek (a full decode still reports it)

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
