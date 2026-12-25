# Juno

Juno is a web-based AI composer for the Yamaha MONTAGE M8x synthesizer. It generates layered MIDI parts (pad, lead, bass), sends them to the synth over MIDI, and streams USB audio back to the browser in real time.

## Architecture

- Frontend (`web/`): React 19 + TypeScript + Vite app for prompt-to-music creation, MONTAGE M patch browsing, live hardware telemetry, and real-time PCM playback via `AudioWorklet`.
- Backend (`server/`): FastAPI server for LLM composition (Anthropic/OpenAI), MIDI playback (`mido` + `python-rtmidi`), USB audio capture (`sounddevice`), MIDI/WAV export, and WebSocket/WebRTC audio streaming.
- Patch database (`server/data/patches.json`): 3,487 Yamaha MONTAGE M presets with category, sub-category, bank MSB/LSB, and program numbers.

## Quick start

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cd web
npm ci
npm run build
```

Run the backend (serves `web/dist` automatically when built):

```bash
python3 -m server.app
```

## Development mode

```bash
./dev.sh
```

`dev.sh` starts `uvicorn server.app:app --reload --reload-dir server` on `JUNO_PORT` (default `8000`) and Vite HMR on `JUNO_WEB_PORT` (default `5173`), proxying `/api` and `/ws` to the backend.

## Key API endpoints

- `GET /api/health`: backend, MIDI port, audio device, WebRTC, and active LLM status
- `GET /api/llm/config`, `POST /api/llm/config`: inspect or update the active LLM provider and model
- `POST /api/session/start`: start a step-by-step composition session
- `POST /api/session/generate-layer`: generate a `pad`, `lead`, or `bass` layer
- `POST /api/session/improve`: revise layers with musical feedback
- `POST /api/play`, `POST /api/stop`: control MIDI playback
- `GET /api/export`: export the current composition as a Standard MIDI Type 1 file
- `POST /api/export/audio` (and `GET /api/export/audio`): record and export stereo WAV audio
- `GET /api/patches`: filter and search the 3,487 MONTAGE M patches
- `POST /api/sound/{channel}/select`, `POST /api/sound/{channel}/preview`: select or audition a patch
- `WS /ws`, `WS /ws/audio`, `WS /ws/rtc`: control events, raw s16le PCM streaming, and WebRTC signaling

## Verification and tests

```bash
# Python lint and unit tests
ruff check server tests
pytest

# Frontend lint, typecheck, build, and AudioWorklet DSP tests
cd web
npm run lint
npm run build
node --test tests/audio-processor.test.mjs
```

## Audio and device notes

- When no MONTAGE audio input is attached, Juno refuses to capture the host default microphone unless `JUNO_ALLOW_DEFAULT_MIC=1` is explicitly set.
- `web/public/audio-processor.js` resamples incoming PCM (for example 44.1 kHz) to the browser `AudioContext` sample rate (for example 48 kHz) with smooth startup and underrun fades.
- On iOS Safari and Chrome, `AudioContext` resumes on user interaction.
- See [docs/improvement-roadmap.md](docs/improvement-roadmap.md) for the ranked engineering roadmap.
