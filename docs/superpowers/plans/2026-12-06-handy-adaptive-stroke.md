# Handy Adaptive Stroke Implementation Plan

> **For agentic workers:** Use `superpowers:executing-plans` for this plan. Keep results from the physical bench and from automated fixtures in the acceptance notes.

**Goal:** Measure the physical full-cycle limits of Handy 1 and use them to shorten the upper reach at high tempos while preserving the chosen lower endpoint.

**Architecture:** `Metronome.motion_frame` supplies each slot's actual duration and hit mask. The Handy Cloud planner chooses a physically reachable upper point from the calibrated motion limits and uses existing HSP replacement, acknowledgement, and stop handling. The saved manual BPM setting remains the input to the game. Handy applies a device-specific ceiling for its sessions.

**Tech stack:** Python 3.12, FastAPI, browser ES modules, Playwright and a local C920 bench.

**Spec:** The approved adaptive variant in the current Handy discussion and [the integration notes](../../research/handy-integration.md).

## Global constraints

- One audible tick starts one lower-to-upper-to-lower cycle. The lower point changes only when the user changes the lower slider. Rest and silent slots do not add motion cycles.
- Use physical millimeters and the device's actual native range. Never write the device's hardware limits as part of play.
- Keep the existing armed handoff, finite buffer, common first tick, stop confirmation, and no automatic restart after a fault.
- Preserve the saved manual BPM, presets, counters and event timing. Bundle the existing Handy work and the new change in one PR.

## Tasks

### 1. Measure the real motion envelope

- [x] Check the mounted device and camera framing, verify a stopped device and empty buffer, and measure the native boundaries. Calibrate the camera against stationary positions on the rail and retain frame timing.
- [x] At approximately 100%, 80%, 60%, 40%, 25%, 15%, 10% and 5% widths, sweep BPM up to the first incomplete cycle within the published 400 mm/s bound. Include `20–80%` at 115 BPM and nearby values if they fit that bound. Repeat the threshold candidates independently and verify at least one offset narrow range. Send finite sequences and confirm stop after each case.
- [x] Save commanded BPM, actual endpoints, returning cycle intervals, sample uncertainty, repetition counts, and failures. Record any bound that could not be measured and adopt a conservative profile from repeatable passes. Record findings in `docs/research/handy-integration.md`.

### 2. Use the measured limits in motion and settings

- [x] In `edging_hub/handy_cloud.py` or a small sibling module, derive an upper target for every audible slot from its length, selected stroke and the measured envelope. Test full reach at slow tempo, upper-only shortening, recovery on deceleration, skipped beats, and rounding to the hardware scale.
- [x] In `edging_hub/live.py`, `edging_hub/app.py` and the settings/Handy UI, report the calibrated ceiling for the configured device, validate edited values, and use the applied global maximum before computing the preset percentage. Preserve manual play and the saved maximum across connection changes. Display the selected and effective stroke in the existing panel.
- [x] Verify live slider updates and pattern ramps against the same scheduled beat timestamps. Exercise moves across the current position, rejected edits, unknown hardware calibration, pause, network loss, and late acknowledgements with targeted tests.

### 3. Show synchronized motion on the game screen

Feature request added while the goal was paused. Include the manual and Handy 1 views and the Ruin and Full effects in this stage and PR #30. The following design is a proposal for implementation when work resumes.

- Place a compact, non-interactive view at the lower right, above the existing controls and status. Use a stylized fist around a fixed vertical rod for manual play and a recognizable Handy 1 housing, rail and moving holder in device mode. РУБИН proposes a roughly 112 × 144 px translucent panel in the existing charcoal and warm gold palette, a 64 × 86 px compact form for narrow windows, and hiding it where the mixer or critical game controls need the space. Keep controls, prompts and the center of the media clear. The media visibility toggle affects the media alone.
- In manual play, take phase from the same timestamped ticks, hit mask and browser clock as the metronome and the track. One tick marked audible starts one full bottom → top → bottom cycle in its slot, including when the audio volume is zero. Use the actual slot length through patterns, tempo ramps and skipped beats in the rhythm mask. Freeze on pause, stand still at 0 BPM and during silent slots, and resume on the shared timeline without replaying past ticks.
- In Handy mode, render the last acknowledged HSP trajectory from the movement planner on the same synchronized clock. Use the actual lower and upper positions of each accepted cycle. Keep the rail fixed on screen so shorter travel and changes to either slider are visible. Show the adapted upper position at high BPM and the full selected range as tempo drops. Replace only future motion when new points are acknowledged. Stop animating when movement is stopped or the data are stale. The acknowledged path is a synchronized estimate of the holder's physical position. Use device position feedback to verify it on the bench where available.
- End the browser's motion preview at the same current phase boundary for ordinary and preparatory Edge. The device still receives its independently acknowledged trajectory. Report the pause or loss of movement without switching a Handy session to the moving manual view.
- Trigger a small group of white drops running from the top down the rod after a credited Ruin. After a confirmed Full, use a larger, short-lived upward and outward splash, partly extending beyond the device view. РУБИН proposes 3–5 drops for about 0.8 s in Ruin and a translucent fan of 12–18 particles for about 1.1 s in Full. Keep prompts, controls and the center of the media visible. Use the same timing for intermediate and final outcomes. This proposal uses confirmation or credit rather than the preparatory Edge or reveal, so the effect never announces the outcome early. Use a unique event ID and expiry to avoid replays after a repeated frame or reconnect. Leave premature `O` and Denial without this Full effect.
- Keep the phase and position inputs independent of the artwork. Use a dedicated Handy 2 Pro model view when that device is integrated and tested. Add a separate Civet pressure illustration beside the motion view during the Civet stage. Its visual compression follows the live pressure stream recorded in the telemetry log. The Civet requirements and acceptance belong to the Civet specification. Both indicators can appear together.
- [ ] Agree on the visual treatment before implementation. Consider original lightweight 2D artwork first. Use an external model or asset only if its license permits redistribution in this project, and record attribution where required. Provide a reduced-motion view with minimal or static feedback.
- [ ] In Chrome, verify manual and Handy mode, one cycle per audible tick, 0 BPM, silence in patterns, pause and resume, and a tempo change with and without a slider edit. Compare the accepted trajectory across slow and fast preset phases with Handy 1 bench movement. Verify Ruin and Full as both intermediate and final events, repeat/reconnect behavior, no early reveal and the layout over portrait and landscape media and on a narrow window.

### 4. Accept and release the combined change

- [ ] Run full Python, audio, linters and local Chrome scenarios. On the actual device confirm widening and narrowing from the top, a user edit during a ramp, and the stop conditions.
- [ ] Prepare one PR with the scoped Handy changes against current `main`. Verify the full Windows browser suite and obtain independent КОНТУР/Astra review of the exact head SHA. Resolve blocking findings and rerun gates on each changed head.
- [ ] After successful CI, merge that SHA, verify `main` CI and deployment, and smoke-check the live instance without starting unexpected motion.
