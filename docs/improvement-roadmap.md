# Juno improvement roadmap

This roadmap ranks 24 engineering, DSP, MIDI, LLM, and UI improvements for `/Users/luke/atlas/projects/juno`. Every item is grounded in our Stage 1 full-codebase audit and Stage 2 live audio and Web UI verification on `origin/main` (`7c1a2b8`).

## Stage 2 baseline measurements

- Web build (`cd web && npm run build`): failed with 1 TypeScript error (`TS2339` on `RTCRtpReceiver.playoutDelayHint` at `web/src/hooks/useAudioStream.ts:376`).
- Web lint (`cd web && npm run lint`): failed with 1 ESLint error (`@typescript-eslint/no-explicit-any` at `web/src/hooks/useAudioStream.ts:388`).
- Python lint (`ruff check server main.py midi_utils.py deprecated`): 112 findings, including `ASYNC251` (blocking `time.sleep` inside async routes), 42 `BLE001`, 10 `S110`, 10 `F401`, and 8 `PLW0602`.
- Automated tests: 0 Python tests and 0 frontend tests.
- Live Web UI capture (`http://127.0.0.1:18201`, [before-web-probe.json](file:///Users/luke/atlas/projects/juno/docs/audit-artifacts/before-web-probe.json)): browser tab title rendered as `"web"`, `/api/health` reported `"audio_device": "hw:2,0"` on macOS with zero MIDI ports, React StrictMode closed the initial WebSocket before handshake, cross-port local dev hit CORS errors, and Step 1 showed no hardware status or sound browser entry.
- Live MIDI export and audio render probe ([before-audio-probe.json](file:///Users/luke/atlas/projects/juno/docs/audit-artifacts/before-audio-probe.json), [before-audio-analysis.png](file:///Users/luke/atlas/projects/juno/docs/audit-artifacts/before-audio-analysis.png)): exported a 3-layer Vangelis Dm9 sample to Standard MIDI Type 1 (406 bytes, 4 tracks, 33 balanced note-on/note-off pairs, 10.567 s) and rendered a 44.1 kHz stereo WAV (11.767 s, -8.47 dBFS peak, -20.03 dBFS RMS, 0 clipped samples, 0 NaN/Inf, stereo correlation 0.776). Probing `server/models.py` caught `note_to_midi("Dbb4") == 48` (off by 12 semitones), probing `server/audio.py` caught silent fallback to `MacBook Pro Microphone` when MONTAGE is absent, and probing `server/patches.py` confirmed `Pad/Choir` (425) and `Drum / Perc` (206) return `count: 0`.

## Stage 4 sprint before and after summary

| Gate or metric | Before (`7c1a2b8`) | After (Stage 4 sprint) |
| --- | --- | --- |
| Web build (`tsc -b && vite build`) | Failed (`TS2339` in `useAudioStream.ts:376`) | Passed (236.96 KB JS / 73.52 KB gz, 29.37 KB CSS / 5.54 KB gz) |
| Web lint (`eslint .`) | Failed (1 error, `@typescript-eslint/no-explicit-any` at `L388`) | Passed (0 errors, 0 warnings; includes `public/audio-processor.js` and DSP tests) |
| Frontend AudioWorklet DSP tests (`node --test`) | 0 tests | 5/5 passed (44.1 to 48 kHz pitch <1% error, 0 underruns over 1 s, channel bounds, smooth fades) |
| Python lint (`ruff check server tests`) | 112 errors (including `ASYNC251`, 42 `BLE001`, 10 `S110`) | 0 errors, 0 suppressions |
| Python tests (`pytest`) | 0 tests | 19/19 passed in 3.6 s (hardware-free unit and FastAPI integration suites) |
| `note_to_midi("Dbb4")` / `note_to_midi(" c4 ")` | `48` (off by 12 semitones) / `ValueError` | `60` (`C4`) / `60` (`C4`) |
| `patches.py` category counts (`Pad/Choir`, `Drum / Perc`) | `0` / `0` | `425` / `206` (sum = `3,487`) |
| Missing MONTAGE audio device selection | Silently captured `0: MacBook Pro Microphone` | Returns `None` unless `JUNO_ALLOW_DEFAULT_MIC=1` |
| Live Web UI (`http://127.0.0.1:18201`, [after-verification.json](file:///Users/luke/atlas/projects/juno/docs/audit-artifacts/after-verification.json)) | Tab title `"web"`, CORS errors, WS StrictMode failure, `"audio_device": "hw:2,0"`, no status strip or Sound Browser entry on Step 1 | Tab title `"Juno | AI Synth Composer"`, 0 console/page/HTTP errors, `/api/health` accurate, live Studio Status Strip, 4 Vibe Presets, accessible Sound Browser (`role="dialog"`, Escape close, Load More holds 60 to 120 sounds without resetting) |

## Rank-ordered improvements

### 1. Fix AudioWorklet 44.1 to 48 kHz resampling, click-free fades, channel bounds, and WebRTC/WS stream races
- Status: Completed (Stage 4 sprint)
- Area: Frontend DSP and real-time audio transport
- Targets: `web/public/audio-processor.js` (`PCMProcessor.readPCM`, `PCMProcessor.process`, `_writeInt16PCM`, `_dropOldestSamples`), `web/src/hooks/useAudioStream.ts` (`initAudioContext`, `initScriptProcessor`, `startStreamingWebSocket`, `startStreamingWebRtc`, `startStreaming`)
- Root cause: `AudioContext` runs at 48 kHz on most hosts while the server streams 44.1 kHz PCM. `PCMProcessor` ignores the AudioWorklet global `sampleRate` and plays 1:1 (+8.84% speed, +1.47 semitones sharp, underrun every ~1 s). `ScriptProcessorNode` iterates `ch` outside `i` and stalls the left channel on one sample. `useAudioStream.ts` fails `tsc -b` (`L376`) and `eslint` (`L388`), drops `audio_config` if it arrives before `onopen` resolves, freezes 8 s per Play when WebRTC fails, omits a muted `<audio>` sink in Chromium, and lacks an in-flight start lock.
- Fix: Implement fractional-phase linear resampling with gentle drift trim, stereo-safe output bounds, startup fade-in and zero-frame decay-to-zero fade-out, inverted `ScriptProcessorNode` loops, typed `RTCRtpReceiver`/`HTMLAudioElement` extensions, pre-attached WS handlers, fast-fail WebRTC fallback with cached disable state, ICE candidate queuing, and a start generation guard.

### 2. Fix WAV recording pipe deadlock, silent microphone capture privacy bug, and macOS backlog trimming
- Status: Completed (Stage 4 sprint)
- Area: Python audio capture and WAV export
- Targets: `server/audio.py` (`_select_input_device_index`, `_audio_capture_process`, `_audio_record_process`, `AudioCapture.start`, `AudioCapture.stop`, `AudioCapture._reader_loop`, `AudioCapture.record`)
- Root cause: `AudioCapture.record()` calls `proc.join()` before draining `result_queue`, deadlocking any WAV over ~0.35 s (~64 KB OS pipe buffer) until timeout terminates the child and returns `None`. `_select_input_device_index()` silently falls back to the laptop microphone when MONTAGE is absent. `_reader_loop()` calls `multiprocessing.Queue.qsize()`, which raises `NotImplementedError` on macOS, and iterates `_callbacks` without a lock. `start()` sleeps 150 ms instead of handshaking child readiness.
- Fix: Drain `result_queue.get(timeout=...)` before `proc.join()` and close queues cleanly; require an explicit synth match unless `JUNO_ALLOW_DEFAULT_MIC=1`; add a child readiness `Event`; replace `qsize()` with non-blocking bounded draining; guard `_callbacks` with a lock; add refcounted capture lifecycle helpers (`retain_capture`/`release_capture`).

### 3. Unblock the FastAPI event loop, fix export timing race, eliminate state field loss, and harden WS/CORS/Supabase
- Status: Completed (Stage 4 sprint)
- Area: FastAPI backend, concurrency, and security
- Targets: `server/app.py` (`api_generate`, `api_play`, `api_stop`, `api_export_audio`, `api_library_save`, `api_mute_layer`, `api_delete_layer`, `audio_websocket`, `rtc_websocket`, `websocket_endpoint`, `broadcast`, `CORSMiddleware`), `server/supabase.py`, `server/logger.py`, `server/__init__.py`
- Root cause: Sync LLM, MIDI, audio recording, and Supabase calls run directly inside `async def` routes and stall live audio for 5 to 30 s. `playback_started.set()` fires before MIDI playback begins. `api_stop` and `on_complete` stop global `AudioCapture`, killing live listeners and leaving `/ws/audio` leaked forever on `audio_queue.get()`. Rebuilding `Sample`/`Layer` drops `prompt`, `key`, `time_signature`, `portamento`, and `patch_id`. CORS regex is unanchored (`https://.*\.vercel\.app`), `device_id` allows storage path traversal under the Supabase service key, and `ColoredFormatter` drops exception tracebacks.
- Fix: Offload blocking I/O via `asyncio.to_thread()`; signal export readiness from `player.play_sync(on_started=...)` and support `POST /api/export/audio`; refcount capture across WS/RTC consumers and race queue reads against disconnect; use `model_copy(update=...)`; anchor CORS regex with local dev and env allowlist; validate `device_id` as UUID and use `.maybe_single()`; format tracebacks in `ColoredFormatter`; mount `web/dist` when built and add `if __name__ == "__main__"`.

### 4. Fix broken UI model/provider selector, blind layer improvement, OpenAI reasoning models, and prompt wiring
- Status: Completed (Stage 4 sprint)
- Area: LLM composition pipeline and prompt system
- Targets: `server/llm.py` (`generate_single_layer`, `improve_layers`, `_get_layer_specific_prompt`, `build_layer_context`, `_detect_genre`, `extract_json`, `repair_truncated_json`), `server/llm_providers.py` (`OpenAIProvider.complete`, `AnthropicProvider.complete`, `set_config`), `server/prompts/loader.py` (`_load_examples_from_file`, `get_system_prompt`)
- Root cause: `generate_single_layer()` and `improve_layers()` instantiate `LLMConfig()` instead of `get_config()`, turning the UI model selector into a no-op. `improve_layers()` omits actual notes, untouched chords, and `sample.prompt`. `OpenAIProvider` sends `temperature` to `o3`/`o4-mini`, and switching providers retains stale model IDs. `_get_layer_specific_prompt()` drops `bpm`, contradicts bass root instructions with counterpoint text, and ignores 4 chord files (`blues`, `funk`, `indie`, `synthwave`). `loader.py` leaves `#` comment headers glued onto Example 1 of all 26 prompt files and re-reads system prompts from disk on every call.
- Fix: Wire `get_config()` across all flows, pass full musical context into `improve_layers()`, omit `temperature` on reasoning models and reset/validate models on provider switch, inject `bpm`/`prompt`/full chord roots cleanly, use word-boundary genre detection including all 15 chord files, implement stack-based JSON repair, strip `#` headers, and cache system prompts.

### 5. Fix MIDI playback locks, macOS CoreMIDI detection, `Dbb` octave bug, note validation, and MIDI export fidelity
- Status: Completed (Stage 4 sprint)
- Area: Core music data models, MIDI player, and SMF export
- Targets: `server/player.py` (`SamplePlayer.connect`, `disconnect`, `_compile_sample`, `play`, `play_sync`), `server/models.py` (`DOUBLE_FLAT_MAP`, `Note`, `Patch`, `StartSessionRequest`, `GenerateRequest`, `Sample`), `server/export.py` (`sample_to_midi_file`)
- Root cause: `SamplePlayer.connect()` requires `"MIDI 1"` and misses macOS CoreMIDI `"Port1"`. `self.port.send()` has no lock, `disconnect()` closes the port before `stop()`, `_compile_sample()` sorts only by timestamp (allowing `note_on` before `note_off`), and `on_complete` fires even when aborted by `stop()`. `DOUBLE_FLAT_MAP` maps `Dbb4` to MIDI 48 (`C3`) instead of 60 (`C4`). `Note` skips pitch/timing validation. `sample_to_midi_file()` truncates fractional ticks with `int()` and drops CC7/CC65/CC5.
- Fix: Match `"Port1"` and `JUNO_MIDI_PORT`, lock `self.port`, stop before disconnect, sort by `(time, event_order)`, fire `on_complete` only on natural finish, add `on_started` hook to `play_sync`, fix `Dbb` octave math, validate `Note` and request bounds in Pydantic, and emit CCs with rounded ticks in MIDI export.

### 6. Fix patch database category counts, O(1) lookup, and default sound recommendations
- Status: Completed (Stage 4 sprint)
- Area: MONTAGE M patch database (3,487 presets)
- Targets: `server/patches.py` (`get_categories`, `get_patch_by_id`, `get_patches`, `SOUND_TYPE_CATEGORIES`)
- Root cause: `get_categories()` slugifies `patch.category.lower().replace(" ", "-")`, producing `"pad/choir"` and `"drum-/-perc"` instead of `"pad-choir"` and `"drum--perc"`, so the largest category (`Pad/Choir`, 425 patches) and `Drum / Perc` (206 patches) always report `count: 0`. `get_patch_by_id()` scans all 3,487 items linearly, `patches.json` `defaults` are unused, `Piano` (168 patches) is hidden from pad/lead pickers, and negative `offset`/`limit` slice backwards.
- Fix: Match counts by canonical category name, index patches by ID in a dictionary, expose `get_default_patch_id()`, include `Piano` in pad/lead recommendations, and clamp pagination inputs.

### 7. Fix frontend state bugs, deduplicate dead modules, and upgrade Studio UI/UX and accessibility
- Status: Completed (Stage 4 sprint)
- Area: React UI, UX, and accessibility
- Targets: `web/src/App.tsx`, `web/src/App.css`, `web/src/index.css`, `web/index.html`, `web/vite.config.ts`, `web/src/config.ts`, `web/src/constants.ts`, `web/src/types.ts`, `web/src/services/api.ts`
- Root cause: Clicking "Load more" in the sound picker resets to page 1 after 200 ms because `patchOffset` is in `fetchPatches` deps. `localStorage` favorites/recents are wiped on StrictMode mount. `/ws` never reconnects, ignores `patch_selected`, and leaves `playing` stuck on disconnect. `config.ts`, `constants.ts`, `types.ts`, and `services/api.ts` are unused duplicates while `App.tsx` bypasses the Vite proxy. The UI lacks `<title>Juno</title>`, hardware/MIDI status feedback, quick-start prompt presets, a global Stop button, accessible modal/form semantics, WCAG AA contrast, and a non-spinning `.regen` container.
- Fix: Wire `config.ts`, `constants.ts`, `types.ts`, and `services/api.ts`; fix `patchOffset` + `AbortController`, lazy `localStorage` init, `/ws` auto-reconnect, global Stop transport, and Vite proxy config; add a live Studio Status Strip (`/api/health`, MIDI readiness, active LLM model, direct Sound Browser access), quick-start vibe presets, accessible Sound Picker dialog with inline preview, WCAG AA contrast tokens, `:focus-visible`, and `prefers-reduced-motion`.

### 8. Establish automated Python and DSP test suites, Ruff/ESLint gates, and reliable dev scripts
- Status: Completed (Stage 4 sprint)
- Area: Testing, tooling, and developer experience
- Targets: `pyproject.toml`, `tests/`, `web/tests/audio-processor.test.mjs`, `web/eslint.config.js`, `dev.sh`, `.env.example`, `deploy/juno.service`, `README.md`, `CLAUDE.md`
- Root cause: The repo has 0 tests, no `pyproject.toml`, 112 Ruff issues, `dev.sh` fails on macOS Bash 3.2 (`wait -n`) and `python`, `.env.example` documents only 1 of 10 env vars, `deploy/juno.service` omits `SupplementaryGroups=audio` and clean teardown, and `README.md`/`CLAUDE.md` contain drifted endpoints and nonexistent scripts.
- Fix: Add `pyproject.toml`, hardware-free `pytest` suites covering models/export/patches/prompts/audio/player/LLM/API, Node DSP tests for `PCMProcessor`, ESLint coverage for `audio-processor.js`, macOS-safe `dev.sh`, complete `.env.example`, hardened `deploy/juno.service`, and synchronized docs.

### 9. Unified 48 kHz shared-memory audio hub with synchronized WAV tap and silence-tail detection
- Status: Planned (ambitious DSP architecture leap)
- Area: Real-time audio engine and Pi deployment
- Targets: `server/audio.py`, `server/app.py`
- Proposal: Replace dual capture/record subprocesses with one persistent 48 kHz lock-free `multiprocessing.shared_memory` ring buffer (matching MONTAGE M 4-Stereo native 48 kHz and Opus 20 ms frames with zero resampling). Fan out zero-copy chunks to WebSocket PCM, WebRTC Opus, and an in-memory WAV tap synchronized to MIDI start plus RMS silence-tail auto-stop so reverb tails never clip and ALSA never hits `Device unavailable`.

### 10. Built-in software synth fallback (`MidiBackend` / `AudioBackend` protocols) for hardware-free studio mode
- Status: Planned (ambitious synth/architecture leap)
- Area: Offline synthesis and hardware abstraction
- Targets: `server/player.py`, `server/audio.py`, `server/app.py`, `server/export.py`
- Proposal: Abstract MIDI output and audio capture behind clean protocols and ship a lightweight built-in polyphonic preview synth (or optional FluidSynth SF2 renderer) so users without a connected MONTAGE M8x can generate, audition, play back over live WebSocket audio, and export real WAVs anywhere.

### 11. Interactive multi-layer Piano Roll with synchronized playhead, mute/solo, and direct note editing
- Status: Planned (ambitious DAW UI leap)
- Area: Frontend composition workspace
- Targets: `web/src/App.tsx`, new `web/src/components/PianoRoll.tsx`
- Proposal: Render Pad, Lead, and Bass `Note[]` lanes on a HiDPI canvas/SVG bar-beat grid with velocity opacity, a smooth playhead synchronized to `playback_started.duration` and `AudioContext.currentTime`, Spacebar play/stop, per-layer mute/solo wired to `/api/layer/{id}/mute`, and drag-to-edit pitch/timing.

### 12. Native structured outputs (JSON Schema / tool calls) plus deterministic music-theory validator
- Status: Planned (ambitious LLM reliability leap)
- Area: AI music generation quality
- Targets: `server/llm.py`, `server/llm_providers.py`
- Proposal: Migrate Anthropic and OpenAI calls to strict JSON Schema / tool-calling structured outputs to eliminate markdown extraction and truncation repair failures, backed by a deterministic post-validator checking key/scale coherence, beat bounds `[0, bars * numerator)`, monophonic lead overlaps, and register ranges with one-pass self-repair.

### 13. Real-time Audio Studio HUD with stereo VU meters, oscilloscope, and transport telemetry
- Status: Planned (ambitious audio UX leap)
- Area: Frontend audio observability
- Targets: `web/src/hooks/useAudioStream.ts`, `web/public/audio-processor.js`, `web/src/App.tsx`
- Proposal: Tap an `AnalyserNode` in `useAudioStream` for 60 fps stereo peak/RMS VU meters and a compact waveform oscilloscope, paired with live telemetry showing transport mode (`WebRTC` vs `WS`), buffer depth in ms, clock-drift ppm, and underrun count.

### 14. High-precision drift-free MIDI scheduler with program-change preroll and live loop/seek
- Status: Planned (ambitious MIDI engine leap)
- Area: Hardware synthesizer timing and expression
- Targets: `server/player.py`, `server/app.py`
- Proposal: Upgrade `SamplePlayer` to a hybrid sleep-plus-spin monotonic clock scheduler with configurable program-change settle preroll (20 to 40 ms before beat 0), verified MONTAGE M Kbd Ctrl SysEx, live loop toggle, beat seek, real-time mute while playing, and CC1/CC11 expression curves.

### 15. Virtualized 3,487-patch browser with server-backed favorites, recents, A-Z index, and LLM patch auto-matching
- Status: Planned (ambitious synth workflow leap)
- Area: Sound design and patch discovery
- Targets: `web/src/App.tsx`, `server/patches.py`, `server/llm.py`
- Proposal: Virtualize the patch list for smooth scrolling across all 3,487 MONTAGE M presets, move Favorites/Recents/A-Z filtering server-side so they span all pages instead of the first 60 items, add keyboard arrow navigation, and let the LLM recommend matching MONTAGE M patches per generated layer using category/sub-category tags.

### 16. Unified, CI-validated prompt corpus with dynamic key transposition and bar scaling
- Status: Planned (ambitious prompt engineering leap)
- Area: Prompt dataset quality
- Targets: `server/prompts/chords/*.txt`, `server/prompts/melodies/*.txt`, `server/prompts/loader.py`
- Proposal: Convert all 375 chord and 155 melody text examples into a structured, CI-validated JSON/YAML corpus (eliminating the 21 duplicate groups, voicing spread contradictions, and overlapping melody notes), prune or complete the 16 missing genres in `GENRES`, and programmatically transpose selected examples to the requested `key` and `bars` before prompting.

### 17. Modular frontend studio architecture exposing hidden backend features (library drawer, single-layer edit, delete)
- Status: Planned (frontend architecture cleanup)
- Area: Frontend maintainability and feature parity
- Targets: `web/src/App.tsx`, `web/src/hooks/`, `web/src/components/`
- Proposal: Split the monolithic 977-line `App.tsx` into focused hooks (`useJunoSocket`, `useHealth`, `usePatchBrowser`) and components, and expose already-implemented backend routes: per-layer AI edit (`/api/layer/{id}/edit`), layer delete, and a Supabase Library drawer (`/api/library*`) with inline audio playback.

### 18. Multi-session persistence and scoped authentication for remote Pi/Tailscale deployments
- Status: Planned (backend architecture and security)
- Area: Multi-user safety and persistence
- Targets: `server/app.py`, `server/supabase.py`, `deploy/juno.service`
- Proposal: Replace module-level `current_sample` and `current_patches` globals with SQLite/Supabase session storage keyed by session ID, add bearer-token auth middleware protecting paid LLM and live audio endpoints, bind `juno.service` to `127.0.0.1` behind a reverse proxy, and support multiple concurrent browser tabs without clobbering state.

### 19. Raspberry Pi production appliance packaging and USB hotplug recovery
- Status: Planned (hardware Pi leap)
- Area: Edge hardware reliability
- Targets: `deploy/juno.service`, `server/player.py`, `server/audio.py`
- Proposal: Add automatic USB MIDI/Audio hotplug reconnection (udev rules or periodic reconnect + `/api/midi/reconnect` endpoint), real-time audio scheduling priority (`Nice=-10`, `LimitRTPRIO=95`), hardware health telemetry (CPU temp, ALSA xrun counter), and reproducible `uv.lock` Python 3.11-3.13 deployment extras (`[hardware]`, `[rtc]`, `[cloud]`).

### 20. Archive or remove 7.68 MB of tracked MONTAGE manual copies and dead legacy files
- Status: Planned (repository hygiene)
- Area: Git repo size and clarity
- Targets: `montage_en_rm_b0.pdf` (5.58 MB), `montage_en_rm_b0.extracted.txt` (698 KB), `montage_en_rm_b0.md` (392 KB), duplicate `montage_en_rm_b0.pdf.txt` and `montage_en_rm_b0.txt` (395 KB each, identical MD5), `montage_selected_pages.txt` (218 KB), `AUDIO_IMPROVEMENT_PROMPT.md`, empty `Untitled/` and `.cursor/`, broken `main.py` and `deprecated/songs/`
- Proposal: Move reference manuals out of Git tracking (or into external storage/LFS), mine classic voicings from `deprecated/songs/{vangelis,jazz,rnb}.py` into the validated prompt corpus, and remove dead entry points after user sign-off.

### 21. Minify and pre-index `server/data/patches.json` and restore Data List generator script
- Status: Planned (performance and maintainability)
- Area: Patch database packaging
- Targets: `server/data/patches.json`, `server/patches.py`, `server/scripts/generate_patches_from_datalist.py`
- Proposal: Drop the 100%-redundant `tags` array (`[category, sub_category]`) and minify `patches.json` (shrinking from 903 KB / 45,405 lines to ~420 KB, >50% smaller and faster cold parse), and restore the missing Yamaha Data List Excel parser script referenced by `README.md`.

### 22. Fix WebRTC Opus pacing, PTS continuity, and dead ICE listener in `JunoAudioTrack`
- Status: Planned (audio streaming reliability)
- Area: Backend WebRTC pipeline
- Targets: `server/app.py` (`JunoAudioTrack`, `rtc_websocket`)
- Proposal: Pace `JunoAudioTrack.recv()` to exact 20 ms Opus frames, advance PTS accurately across timeout silence and dropped frames, honor `output_channels` consistently between capture and WebRTC frames, and add per-peer stats (`packets_sent`, `frames_dropped`, `queue_depth`) to `/api/health`.

### 23. Enrich MIDI export with patch bank/program metadata, multi-tempo maps, and Ableton clip markers
- Status: Planned (DAW interoperability)
- Area: MIDI export workflow
- Targets: `server/export.py`, `server/models.py`
- Proposal: Embed selected MONTAGE M Bank MSB/LSB + Program Change metadata, key signature `MetaMessage('key_signature')`, humanization micro-timing options, and loop-end marker padding to exact `sample.duration_beats` so dropped clips loop cleanly in Ableton Live and Logic Pro.

### 24. Structured JSON observability, per-stage latency metrics, and LLM cost tracking
- Status: Planned (operations and diagnostics)
- Area: Telemetry and debugging
- Targets: `server/logger.py`, `server/llm_providers.py`, `server/app.py`
- Proposal: Add structured JSON log mode (`JUNO_LOG_FORMAT=json`), record LLM token usage/latency/provider cost per generation, expose audio underrun/drop counters and MIDI jitter metrics on `/api/metrics`, and surface generation timing in the UI.
