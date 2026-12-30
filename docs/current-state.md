# FFA Automations — Current state

Project status reviewed: 21 October 2026. Hub link corrected: 22 October 2026. Use this compact entry point first. [ai-project-state.md](ai-project-state.md) retains the detailed dated engineering log and superseded approaches; read only the task-relevant sections.

## Scope and source of truth
This repo contains FFA uploader/relay automation plus OEV experiment infrastructure. Keep their states separate. The public OEV prototype page is an overview, not authoritative product acceptance. The all-project hub is https://jhnsono.github.io/project-hub/; it is a public directory that links to canonical project boards, roadmaps and handovers. Private records still require GitHub or Google sign-in.

## FFA board
| Stage | Item | Evidence / condition |
| --- | --- | --- |
| Implemented and unit-tested | Camera-neutral YouTube title/description | Main commit a85d003, 15 October; 9 metadata tests recorded passing |
| Reviewed output; partial acceptance | Two 14 October uploads reviewed on 15 October | Titles, intro, booking/shop links, hashtags and media ID confirmed; Monday League paragraph/link missing, exact producing version unverified |
| Code merged 12 Dec; first real run not yet observed | XbotGo concat: GoPro-style title/description, `FFA_EFFECTIVE_AT` from first clip name, original to R2, app told on upload (see the next row). | `scripts/xbotgo_concat.py` |
| Live 24 Dec 2026 (#99); first real upload still to be observed | Every uploader (GoPro, XbotGo, MAX 2) tells FFA Media about a new video with `RUNNER_API_KEY`, the key the relay already uses, when `FFA_INGEST_KEY` is not set. A failed call never fails an upload. The feed job cannot add a video twice: the app keeps one row per YouTube ID. The app's To publish release went live first (ffa-media #543). | `ffa_notify.py`, `tests/test_ffa_notify.py`. The repo variable `FFA_MEDIA_URL`, still wins; past logs show `https://app.officialffa.co.uk` |
| Built 24 Dec, Johnson approved; first real double session still to be observed | XbotGo clips are joined by real gaps (over 8 min = new session), not by clock hour; a session waits until its whole day has been quiet for an hour. Replaces `fix/xbotgo-session-grouping`. XbotGo titles end `\| 7pm \| FOLLOWcam`; GoPro titles now carry the session time (left out when the filming time is unknown). Test case: Wed 23 Dec, 5 clips = 2 videos | `scripts/xbotgo_sessions.py`, `ffa_notify.py` |
| Live 8 Dec (PR #80 + Railway timer verified 13:24Z); recheck pickup still to be observed | GoPro scanner: Railway `gopro-scan-timer` starts it every 15 min (primary), GitHub cron :17/:47 is backup, and held-back files get a follow-up re-check. Replaces GitHub's dropped hourly cron (median real gap was 7.7h) | See 8 Dec entry in ai-project-state.md |
| Switching, 30 Dec 2026 (Johnson approved) | Railway GoPro scanner (`railway_scanner/live.py`, inside service `gopro-scanner-test`, live only with `GOPRO_LIVE=1`): queues finished videos in private storage (not `upload_queue.json`; the token only reads the repo and starts jobs), starts `gopro-upload.yml`, starts `cookie-refresh.yml` when the GoPro login expires. `gopro-scanner.yml` has no schedule and is a manual backup. **To go back:** unset `GOPRO_LIVE`, restore that schedule and the refresh job's re-trigger step, remove `GOPRO_TIMER_OFF` on `gopro-scan-timer`. **Don't delete `gopro-scanner-test`** | 4 of 4 videos matched in test mode, 29 to 30 Dec. First real upload started by Railway still to be observed |
| Live 24 Dec, Johnson approved | Railway scans the XbotGo Inbox every 15 min and starts `xbotgo-concat.yml` (`railway_scanner/xbotgo.py`, inside service `gopro-scanner-test`, after the GoPro test scan; live because `XBOTGO_LIVE=1`). Joining and uploading stay on GitHub. A session is saved as sent before it starts and held for 2 hours, so it can't start twice. Matched the live scanner on both 23 Dec sessions first. Reads the Google login from private R2 (`secrets/google_drive_login.json`) via `share-google-login.yml`; **that login can also upload to YouTube and edit Drive**, which Johnson accepted | `xbotgo-scanner.yml` has no schedule and is a manual backup: never put both on a timer. **To go back:** remove `XBOTGO_LIVE`, restore the schedule. **Don't delete `gopro-scanner-test`** when the GoPro test ends. First session under it still to be observed |
| Decided 24 Dec | GoPro uploads no longer copy originals to Drive `FFA/Sources` (Johnson: not needed). Originals go to YouTube and R2, and stay in GoPro Cloud. Existing Drive files untouched. XbotGo still uses Drive (`Inbox` is its input, `Done` its only saved original) | `gopro_uploader.py` `upload_item` |
| Built 24 Dec; first real YouTube upload from Vultr not yet seen | Automatic Vultr fallback. Railway `upload-fallback` checks every 10 min and moves an upload to `vultr-ffa` only if no GitHub machine ever started it. One at a time, videos up to about 30 GB. Test: 21.5 GB down in 11.8 min, up to R2 in 4.9 min, 111 MB memory | `upload_fallback/watch.py`, `gopro-upload.yml` input `runner`. Limit: the live scanner and cookie refresh still need a GitHub machine to start, so full cover arrives with the Railway scanner |
| Live 24 Dec, Johnson approved | The four jobs that talk to FFA Media (`youtube-relay`, `youtube-feed-poll`, `youtube-websub-resubscribe`, `promote-legacy-clip`) use `https://app.officialffa.co.uk` (Railway `web-v2-beta`), not the old `web` address. The live app accepted all three keys; the first three jobs were run for real from the branch. `promote-legacy-clip`: key only, no real clip promoted. Undo: revert the four URLs | Part of retiring the Railway service `web` |
| Open | GoPro refresh succeeds without resuming original upload | [#53](https://github.com/JhnsonO/ffa-automations/issues/53) |
| Needs revalidation | Relay scheduling gaps and runner separation | Older 24 August entries are proposals/diagnoses, not current proof of runtime failure |
| Parked | Credential review or rotation | Johnson explicitly deferred key work on 21 October |

## OEV milestone evidence
The repository's M1 acceptance gate [#28](https://github.com/JhnsonO/ffa-automations/issues/28) remains open, last updated 6 August, with zero comments at this review. BOM [#24](https://github.com/JhnsonO/ffa-automations/issues/24) and housing [#35](https://github.com/JhnsonO/ffa-automations/issues/35) also remain open. This is evidence of incomplete tracking, not proof that physical work did or did not happen. Require an accepted clip/checklist and a current hardware update before committing new delivery dates.

## Additional observation, 21 October
The live FFA homepage's YouTube player showed “Football Session in Leicester | Monday 19 Oct 2026 | FFA Leicester”, matching the intended camera-neutral title style. The video's description and the exact uploader version that produced it were not verified; do not equate a matching public title with full uploader acceptance.

## Roadmap
1. **Now — reconcile evidence:** observe the next uploader result, revalidate active workflow/runner issues from current logs before changing infrastructure.
2. **Next — bounded fixes:** address confirmed GoPro resume or relay failures with the smallest testable change. Retain existing authentication and working upload behavior.
3. **Later — operational simplification:** review unused workflows and dedicated media-runner scope using current evidence and authorization. Optional issue queues are for explicit capability handoff, never automatic model routing.

## AI working rules
Read CLAUDE.md and the private Drive shared rules before substantial work. The current AI owns the task if it has the tools. No fixed ChatGPT/Claude/Codex roles. Keep frozen production paths, experimental branches and approval boundaries intact. Keep credentials out of new notes, screenshots and logs. Update canonical issues and the relevant current summary after each substantive task.

## Exact next action
Check the missing Monday League description section and producing-version provenance, then inspect current evidence for issue #53 before choosing a repair. For OEV product work, continue from the current private OEV roadmap through the shared hub; old milestone dates are not current commitments.

## Conversation/status reconciliation — 22 October 2026
The previous top-entry-only summary missed the 15 October conversation review of two real 14 October outputs (standard `47RhOWe7qEc`, POV `LlrFomv76-s`). Revised titles/intro, direct booking and shop links, hashtags and media ID were verified. The separate Monday League paragraph/link was absent. Keep that gap and exact uploader provenance open; do not describe all description verification as unstarted.

Read-only ChatGPT automation records now confirm both 22 October scheduled evening tests completed with successful connector pulls and workout-data availability: run `1b0f7508-b468-832d-b0e4-8051a2e0f0c4` completed 18:00:58Z; `3f508748-ed74-832c-acca-6df24787f24b` completed 18:11:44Z. Delivery status remains unknown. First daily 06:50 Europe/London run and delivery acceptance remain open. GitHub manual artifacts are a separate path. No readings or secrets are recorded here.

Detailed 30-task audit: https://github.com/JhnsonO/project-hub/blob/main/docs/open-task-audit-2026-10-22.md. Hub records completed portions separately and preserves remaining acceptance gates. No credential, production or runner changes were made by this documentation audit.
