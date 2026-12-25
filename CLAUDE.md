# CLAUDE.md - Juno project guide

## Project overview

Juno is a web-based AI music composer for the Yamaha MONTAGE M8x synthesizer. It generates layered MIDI compositions from text prompts with Anthropic or OpenAI models, plays them on the synth via MIDI, and streams stereo USB audio back to the browser in real time.

## Architecture

- Frontend (`web/`): React 19, TypeScript, Vite, `useAudioStream` hook, and `web/public/audio-processor.js` (`AudioWorklet` resampler and ring buffer).
- Backend (`server/`): FastAPI REST and WebSocket endpoints (`server/app.py`), MIDI playback (`server/player.py`), audio capture (`server/audio.py`), LLM orchestration (`server/llm.py`, `server/llm_providers.py`), prompt loader (`server/prompts/loader.py`), patch catalog (`server/patches.py`, `server/data/patches.json`), MIDI export (`server/export.py`), and optional Supabase storage (`server/supabase.py`).

## Key files

| File | Purpose |
|------|---------|
| `server/app.py` | FastAPI endpoints, WebSocket/WebRTC handlers, optional `web/dist` mount |
| `server/player.py` | Thread-safe MIDI playback engine with macOS/Linux MONTAGE detection |
| `server/audio.py` | Multiprocessing USB audio capture, consumer refcounting, and WAV recording |
| `server/llm.py` | Layer generation, improvement, genre detection, and JSON recovery |
| `server/llm_providers.py` | Anthropic and OpenAI provider wrappers and runtime model selection |
| `server/models.py` | Validated Pydantic models (`Sample`, `Layer`, `Note`, `Patch`) and `note_to_midi` |
| `server/patches.py` | Indexed lookup and category filtering across 3,487 MONTAGE M presets |
| `web/src/App.tsx` | Step-by-step studio UI, status strip, vibe presets, and sound browser |
| `web/src/hooks/useAudioStream.ts` | WebRTC and WebSocket audio transport hook |
| `web/public/audio-processor.js` | AudioWorklet fractional resampler, drift trim, and click-free ring buffer |

## Development commands

```bash
# Auto-reload backend and Vite frontend
./dev.sh

# Python checks
ruff check server tests
pytest

# Frontend checks
cd web && npm run lint && npm run build && node --test tests/audio-processor.test.mjs
```

## Key API endpoints

- `GET /api/health`: backend, MIDI, audio device, WebRTC, and LLM configuration status
- `GET /api/llm/config`, `POST /api/llm/config`: read or update active LLM provider/model
- `POST /api/session/start`: start a new composition session
- `POST /api/session/generate-layer`: generate a `pad`, `lead`, or `bass` layer
- `POST /api/session/improve`: improve layers using existing notes and chord context
- `POST /api/play`, `POST /api/stop`: control MIDI playback
- `GET /api/export`: export Standard MIDI Type 1 bytes
- `POST /api/export/audio` (and `GET /api/export/audio`): record and export WAV audio
- `GET /api/patches`: search and filter MONTAGE M presets
- `POST /api/sound/{channel}/select`, `POST /api/sound/{channel}/preview`: select or preview a patch
- `WS /ws`, `WS /ws/audio`, `WS /ws/rtc`: studio events, PCM audio stream, and WebRTC signaling

## Audio and recording status

Recent fixes addressed in code:
- Export race and deadlock: `AudioCapture.record()` now drains `result_queue` before `proc.join()`, and `api_export_audio`/`api_library_save` offload recording off the event loop and trigger MIDI synchronization via `player.play_sync(..., on_started=...)`.
- Silent microphone fallback: `_select_input_device_index()` no longer falls back to the host default mic unless `JUNO_ALLOW_DEFAULT_MIC=1` is set.
- AudioWorklet pitch and drift: `PCMProcessor` now resamples `inputSampleRate` to the AudioWorklet global `sampleRate` with smooth fade-in and zero-frame fade-out.
- Consumer lifecycle: `/ws/audio` and `/ws/rtc` use refcounted `retain_capture()`/`release_capture()` instead of stopping global capture during `api_stop`.

Remaining architectural upgrades (single-producer 48 kHz shared-memory audio hub, silence-tail recording stop, software synth fallback, and interactive Piano Roll) are tracked in [docs/improvement-roadmap.md](docs/improvement-roadmap.md).

## Environment variables

See `.env.example` for the full list (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `JUNO_MIDI_PORT`, `JUNO_AUDIO_*`, `JUNO_ALLOW_DEFAULT_MIC`, `JUNO_RTC_*`, `JUNO_CORS_ORIGINS`, `JUNO_LOG_LEVEL`).
