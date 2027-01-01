# Handoff: arbiter

For any model or person picking this repo up without the earlier chats. Written 2026-12-24. Code and docs in this repo win over this page when they differ.

Unmanic plugins and helpers that find and fix broken media.

## Read first
- `README.md`.
- Handoff share: `threads/anime-english-audio.md`.

## Where things stand
- PR 1 (governor fixes) and PR 2 (webhooks and a fast lane) are merged.
- Anime dual audio (`[dualaudio]`, 2026-12-31) is built and tested against fakes only. It is off until the steps in `arbiter/README.md` are done on the server.

## Next steps
- Turn on anime dual audio in `report` mode, then `preview`, then `fetch`.

## Build and check
- See `README.md`; `./build.sh` makes the plugin zip.

## Don't
- Don't let it fill the server's cache disk with work files.
- Don't put addresses, hostnames, logins, people's names or keys in this repo. Secrets live in environment files on the servers; docs name the variable only.
- Don't deploy, restart or change live settings without Wizard's OK. Tag the running image first so there is a way back.

## The rest of the notes
The full handoff (all systems, live paths, per-topic notes, project memory) is on the homelab NAS share: `HomeLab/handoff/START-HERE.md`. It isn't in this repo because it holds private details.
