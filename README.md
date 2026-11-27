# Arbiter

Unmanic plugins for Wizard's homelab.

| Plugin | What it does |
|---|---|
| [Arbiter service](arbiter/README.md) (`arbiter/`) | always-on governor, scanner and library auditor: keeps Unmanic within worker, CPU, GPU and VRAM limits, health-checks every file, and reports titles in the wrong folder, incomplete files, stuck Seerr requests and app health |
| [Media Doctor](media_doctor/README.md) (`media_doctor`) | probes and decodes media like a player would, finds corruption, broken streams, bad timestamps and truncated files, and repairs what it can |

Build the zip to upload to Unmanic with `./build.sh`, then:

```
curl -F fileName=@media_doctor.zip http://UNRAID:8888/unmanic/api/v2/upload/plugin/file
```

Tests: `cd media_doctor && python3 -m unittest discover -s tests -v` (needs ffmpeg with libx264).
