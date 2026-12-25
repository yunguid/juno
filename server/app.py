"""FastAPI backend for Juno."""

import asyncio
import base64
import json
import os
import re
import sys
import threading
import uuid
from contextlib import asynccontextmanager
from fractions import Fraction
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

try:
    import av
    from aiortc import (
        MediaStreamTrack,
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCSessionDescription,
    )
    from aiortc.sdp import candidate_from_sdp

    AIORTC_AVAILABLE = True
    AIORTC_IMPORT_ERROR = ""
except (ImportError, OSError) as exc:
    MediaStreamTrack = None
    RTCPeerConnection = None
    RTCSessionDescription = None
    RTCConfiguration = None
    RTCIceServer = None
    candidate_from_sdp = None
    av = None
    AIORTC_AVAILABLE = False
    AIORTC_IMPORT_ERROR = str(exc)

from .audio import get_audio_capture
from .export import sample_to_midi_file
from .llm import (
    add_layer,
    edit_layer,
    generate_sample,
    generate_single_layer,
    improve_layers,
)
from .llm_providers import (
    AVAILABLE_MODELS,
    DEFAULT_MODELS,
    Provider,
    get_config,
    set_config,
)
from .logger import get_logger, setup_logging
from .models import (
    AddLayerRequest,
    GenerateLayerRequest,
    GenerateRequest,
    Layer,
    LayerEditRequest,
    LibraryListResponse,
    LibrarySample,
    Patch,
    Sample,
    SaveToLibraryRequest,
    SaveToLibraryResponse,
    SelectPatchRequest,
    SoundType,
    StartSessionRequest,
)
from .patches import get_categories, get_patch_by_id, get_patches, get_subcategories
from .player import get_player

# Set up logging
setup_logging("DEBUG")
log = get_logger("app")

# Store current sample in memory (would use DB in production)
current_sample: Sample | None = None
connected_clients: list[WebSocket] = []
rtc_peers: set = set()
_background_tasks: set[asyncio.Task] = set()


def _set_current_sample(sample: Sample | None) -> None:
    """Update module-level current_sample while preserving direct attribute access."""
    globals()["current_sample"] = sample

# Track current patch selections per channel
current_patches: dict[str, Patch] = {}  # {"bass": Patch, "pad": Patch, "lead": Patch}

CORS_ORIGIN_REGEX = (
    r"^(?:https://[a-zA-Z0-9-]+\.vercel\.app|http://(?:localhost|127\.0\.0\.1)(?::\d+)?)$"
)


def _parse_cors_origins(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()]


def _parse_ice_servers(raw: str | None):
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        log.warning("Invalid JUNO_RTC_ICE_SERVERS JSON")
        return None
    if not isinstance(data, list):
        return None
    servers = []
    for item in data:
        if not isinstance(item, dict):
            continue
        urls = item.get("urls")
        if not urls:
            continue
        username = item.get("username")
        credential = item.get("credential")
        servers.append(RTCIceServer(urls=urls, username=username, credential=credential))
    return servers or None


def _sanitize_filename(name: str, extension: str) -> str:
    """Sanitize a sample name into a safe export filename."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("._-")
    base = cleaned[:80] if cleaned else "juno_sample"
    ext = extension.lstrip(".")
    return f"{base}.{ext}"


def _attach_current_patch_to_layer(layer: Layer) -> Layer:
    """Attach the currently selected channel patch to a layer when unset."""
    if layer.patch_id is not None:
        return layer
    selected = current_patches.get(layer.sound.value)
    if selected is None:
        return layer
    return layer.model_copy(update={"patch_id": selected.id, "patch_name": selected.name})


def _attach_current_patches(sample: Sample) -> Sample:
    """Attach currently selected channel patches to all layers without an explicit patch."""
    updated_layers = [_attach_current_patch_to_layer(layer) for layer in sample.layers]
    return sample.model_copy(update={"layers": updated_layers})


def _record_sample_audio_sync(
    sample: Sample,
    player,
    audio,
    extra_time: float = 1.0,
) -> bytes | None:
    """Play a sample over MIDI while recording its audio off the event loop."""
    duration = sample.duration_seconds
    playback_started = threading.Event()
    playback_error: list[BaseException] = []

    def _run_playback() -> None:
        try:
            player.play_sync(sample, on_started=playback_started.set)
        except (RuntimeError, OSError, ValueError) as exc:
            playback_error.append(exc)
            playback_started.set()

    play_thread = threading.Thread(target=_run_playback, daemon=True)
    play_thread.start()

    started = playback_started.wait(timeout=5.0)
    if playback_error:
        raise playback_error[0]
    if not started:
        player.stop()
        raise RuntimeError("Timed out waiting for MIDI playback to start")

    wav_bytes: bytes | None = None
    try:
        wav_bytes = audio.record(duration, extra_time=extra_time)
    finally:
        if wav_bytes is None:
            player.stop()
        play_thread.join(timeout=duration + 2.0)

    if playback_error:
        raise playback_error[0]
    return wav_bytes


def _schedule_broadcast(loop: asyncio.AbstractEventLoop, message: dict) -> None:
    """Schedule a broadcast coroutine onto the event loop from a worker thread."""

    def _spawn() -> None:
        task = asyncio.create_task(broadcast(message))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    try:
        loop.call_soon_threadsafe(_spawn)
    except RuntimeError:
        log.debug("Event loop closed before scheduled broadcast could run")


if AIORTC_AVAILABLE:

    class JunoAudioTrack(MediaStreamTrack):
        """WebRTC audio track that streams audio from MONTAGE capture.

        Optimized for low-latency streaming with adaptive queue management.
        """

        kind = "audio"

        def __init__(self, audio_capture, loop: asyncio.AbstractEventLoop) -> None:
            super().__init__()
            self._audio = audio_capture
            self._loop = loop
            self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)
            self._channels = max(1, int(self._audio.config.output_channels or 2))
            self._sample_rate = int(self._audio.config.sample_rate or 48000)
            self._timestamp = 0
            self._time_base = Fraction(1, self._sample_rate)
            self._callback = None
            self._dropped_frames = 0
            self._total_frames = 0

            def _enqueue(data: bytes) -> None:
                while self._queue.qsize() >= 6:
                    try:
                        self._queue.get_nowait()
                        self._dropped_frames += 1
                    except asyncio.QueueEmpty:
                        break
                try:
                    self._queue.put_nowait(data)
                    self._total_frames += 1
                except asyncio.QueueFull:
                    self._dropped_frames += 1

            def _callback(data: bytes) -> None:
                try:
                    self._loop.call_soon_threadsafe(_enqueue, data)
                except RuntimeError:
                    log.debug("WebRTC audio callback skipped after loop shutdown")

            self._callback = _callback
            self._audio.add_callback(self._callback)

        async def recv(self):
            while True:
                try:
                    data = await asyncio.wait_for(self._queue.get(), timeout=0.5)
                except TimeoutError:
                    samples = self._sample_rate // 50  # 20ms of silence
                    silence = np.zeros((1, samples * self._channels), dtype=np.int16)
                    layout = "stereo" if self._channels == 2 else "mono"
                    frame = av.AudioFrame.from_ndarray(silence, format="s16", layout=layout)
                    frame.sample_rate = self._sample_rate
                    frame.pts = self._timestamp
                    frame.time_base = self._time_base
                    self._timestamp += samples
                    return frame

                if not data:
                    continue

                samples = len(data) // (2 * self._channels)
                if samples <= 0:
                    continue

                audio_arr = np.frombuffer(data, dtype=np.int16).reshape(1, -1)
                audio_arr = np.ascontiguousarray(audio_arr)

                layout = "stereo" if self._channels == 2 else "mono"
                frame = av.AudioFrame.from_ndarray(audio_arr, format="s16", layout=layout)
                frame.sample_rate = self._sample_rate
                frame.pts = self._timestamp
                frame.time_base = self._time_base
                self._timestamp += samples

                if self._total_frames > 0 and self._total_frames % 500 == 0:
                    drop_rate = (self._dropped_frames / self._total_frames) * 100
                    if drop_rate > 1:
                        log.warning(
                            f"[WebRTC] Frame drop rate: {drop_rate:.1f}% "
                            f"({self._dropped_frames}/{self._total_frames})"
                        )

                return frame

        def stop(self) -> None:
            if self._callback:
                try:
                    self._audio.remove_callback(self._callback)
                except (RuntimeError, ValueError) as exc:
                    log.debug(f"Failed to remove WebRTC audio callback: {exc}")
                self._callback = None
            super().stop()
else:
    JunoAudioTrack = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Startup and shutdown events."""
    log.info("=" * 50)
    log.info("JUNO SERVER STARTING")
    log.info("=" * 50)
    log.info(f"PID: {os.getpid()} Python: {sys.executable} ({sys.version.split()[0]})")

    try:
        import sounddevice as sd

        log.info(f"sounddevice: {sd.__version__}")
    except (ImportError, OSError) as exc:
        log.warning(f"sounddevice unavailable: {exc}")

    player = get_player()
    connected = await asyncio.to_thread(player.connect)
    if connected:
        log.info(f"MIDI connected: {player.port_name}")
    else:
        log.warning("MIDI not connected!")
        ports = await asyncio.to_thread(player.list_ports)
        log.info(f"Available MIDI ports: {ports}")

    audio = get_audio_capture()
    devices = await asyncio.to_thread(audio.list_devices)
    log.info(f"Available audio devices: {devices}")

    log.info("Server ready! Waiting for connections...")
    log.info("=" * 50)

    yield

    log.info("Shutting down...")
    if rtc_peers:
        await asyncio.gather(*(pc.close() for pc in list(rtc_peers)), return_exceptions=True)
        rtc_peers.clear()
    if connected_clients:
        await asyncio.gather(
            *(ws.close() for ws in list(connected_clients)),
            return_exceptions=True,
        )
        connected_clients.clear()
    if _background_tasks:
        for task in list(_background_tasks):
            task.cancel()
        await asyncio.gather(*list(_background_tasks), return_exceptions=True)
        _background_tasks.clear()

    await asyncio.to_thread(player.disconnect)
    await asyncio.to_thread(get_audio_capture().stop)


app = FastAPI(title="Juno", lifespan=lifespan)

# CORS - anchored Vercel preview/prod domains, localhost/127.0.0.1 dev ports, plus env allowlist
app.add_middleware(
    CORSMiddleware,
    allow_origins=_parse_cors_origins(os.getenv("JUNO_CORS_ORIGINS")),
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def broadcast(message: dict) -> None:
    """Send a JSON message to all connected WebSocket clients and prune failed sockets."""
    clients = list(connected_clients)
    if not clients:
        return
    log.debug(f"Broadcasting to {len(clients)} clients: {message.get('type')}")
    results = await asyncio.gather(
        *(client.send_json(message) for client in clients),
        return_exceptions=True,
    )
    for client, result in zip(clients, results, strict=True):
        if isinstance(result, BaseException):
            log.debug(f"Pruning disconnected WebSocket client: {result}")
            if client in connected_clients:
                connected_clients.remove(client)


# --- REST Endpoints ---


@app.get("/api/health")
async def health():
    """Health check with hardware, audio, WebRTC, and active LLM status."""
    player = get_player()
    audio = get_audio_capture()
    cfg = get_config()
    log.debug("Health check requested")
    return {
        "status": "ok",
        "midi_connected": player.is_connected(),
        "midi_ports": player.list_ports(),
        "audio_device": audio.get_status_device(),
        "audio_capturing": audio.is_capturing(),
        "rtc_available": AIORTC_AVAILABLE,
        "llm_provider": cfg.provider.value,
        "llm_model": cfg.get_model(),
    }


class LLMConfigRequest(BaseModel):
    provider: str | None = None  # "anthropic" or "openai"
    model: str | None = None


@app.get("/api/llm/config")
async def get_llm_config():
    """Get current LLM configuration."""
    cfg = get_config()
    return {
        "provider": cfg.provider.value,
        "model": cfg.get_model(),
        "available_providers": [p.value for p in Provider],
        "available_models": {p.value: models for p, models in AVAILABLE_MODELS.items()},
        "default_models": {p.value: m for p, m in DEFAULT_MODELS.items()},
    }


@app.post("/api/llm/config")
async def update_llm_config(request: LLMConfigRequest):
    """Update LLM configuration."""
    log.info(f"Updating LLM config: provider={request.provider}, model={request.model}")
    try:
        cfg = set_config(provider=request.provider, model=request.model)
        return {
            "provider": cfg.provider.value,
            "model": cfg.get_model(),
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/sample")
async def get_sample():
    """Get current sample."""
    log.debug(f"Get sample: {'exists' if current_sample else 'none'}")
    if current_sample is None:
        return {"sample": None}
    return {"sample": current_sample.model_dump()}


@app.post("/api/generate")
async def api_generate(request: GenerateRequest):
    """Generate a new sample from prompt."""
    log.info(f"Generating sample from prompt: '{request.prompt[:50]}...'")
    log.info(f"  BPM: {request.bpm or 'auto'}, Bars: {request.bars or 'auto'}")

    try:
        sample = await asyncio.to_thread(
            generate_sample,
            request.prompt,
            request.bpm,
            request.bars,
        )
        sample = _attach_current_patches(sample)
        _set_current_sample(sample)

        log.info(f"Sample generated: '{sample.name}'")
        log.info(f"  {len(sample.layers)} layers, {sample.bpm} BPM, {sample.bars} bars")
        for layer in sample.layers:
            log.info(f"  - {layer.sound.value}: '{layer.name}' ({len(layer.notes)} notes)")

        await broadcast({"type": "sample_updated", "sample": sample.model_dump()})
        return {"sample": sample.model_dump()}
    except Exception as exc:
        log.error(f"Generation failed: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/play")
async def api_play(layers: list[str] | None = None):
    """Play current sample (or specific layers)."""
    if current_sample is None:
        log.warning("Play requested but no sample loaded")
        raise HTTPException(status_code=400, detail="No sample loaded")

    player = get_player()
    if not player.is_connected():
        log.error("Play requested but MIDI not connected")
        raise HTTPException(status_code=503, detail="MIDI not connected")

    if layers:
        log.info(f"Playing layers: {layers}")
        filtered_layers = [
            layer for layer in current_sample.layers if layer.sound.value in layers
        ]
        play_sample = current_sample.model_copy(update={"layers": filtered_layers})
    else:
        log.info("Playing all layers")
        play_sample = current_sample

    log.info(f"  Duration: {play_sample.duration_seconds:.1f}s")

    loop = asyncio.get_running_loop()

    def on_complete() -> None:
        log.info("Playback complete")
        _schedule_broadcast(loop, {"type": "playback_complete"})

    try:
        await asyncio.to_thread(player.play, play_sample, on_complete)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    await broadcast({"type": "playback_started", "duration": play_sample.duration_seconds})
    return {"status": "playing", "duration": play_sample.duration_seconds}


@app.post("/api/stop")
async def api_stop():
    """Stop playback without disturbing active audio stream consumers."""
    log.info("Stopping playback")
    player = get_player()
    await asyncio.to_thread(player.stop)
    await broadcast({"type": "playback_stopped"})
    return {"status": "stopped"}


@app.post("/api/layer/{layer_id}/edit")
async def api_edit_layer(layer_id: str, request: LayerEditRequest):
    """Edit a specific layer."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No sample loaded")

    if not any(layer.id == layer_id for layer in current_sample.layers):
        raise HTTPException(status_code=404, detail=f"Layer {layer_id} not found")

    log.info(f"Editing layer {layer_id}: '{request.prompt[:50]}...'")

    try:
        updated = await asyncio.to_thread(
            edit_layer,
            current_sample,
            layer_id,
            request.prompt,
        )
        _set_current_sample(updated)
        log.info("Layer updated successfully")
        await broadcast({"type": "sample_updated", "sample": updated.model_dump()})
        return {"sample": updated.model_dump()}
    except Exception as exc:
        log.error(f"Layer edit failed: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/layer/{layer_id}/delete")
async def api_delete_layer(layer_id: str):
    """Delete a layer."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No sample loaded")

    log.info(f"Deleting layer {layer_id}")

    new_layers = [layer for layer in current_sample.layers if layer.id != layer_id]
    updated = current_sample.model_copy(update={"layers": new_layers})
    _set_current_sample(updated)

    await broadcast({"type": "sample_updated", "sample": updated.model_dump()})
    return {"sample": updated.model_dump()}


@app.post("/api/layer/add")
async def api_add_layer(request: AddLayerRequest):
    """Add a new layer."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No sample loaded")

    log.info(f"Adding {request.sound} layer: '{request.prompt[:50]}...'")

    try:
        updated = await asyncio.to_thread(
            add_layer,
            current_sample,
            request.prompt,
            request.sound,
        )
        updated = _attach_current_patches(updated)
        _set_current_sample(updated)
        log.info("Layer added successfully")
        await broadcast({"type": "sample_updated", "sample": updated.model_dump()})
        return {"sample": updated.model_dump()}
    except Exception as exc:
        log.error(f"Add layer failed: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/layer/{layer_id}/mute")
async def api_mute_layer(layer_id: str, muted: bool = True):
    """Mute/unmute a layer."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No sample loaded")

    log.info(f"{'Muting' if muted else 'Unmuting'} layer {layer_id}")

    new_layers = [
        layer.model_copy(update={"muted": muted}) if layer.id == layer_id else layer
        for layer in current_sample.layers
    ]
    updated = current_sample.model_copy(update={"layers": new_layers})
    _set_current_sample(updated)

    await broadcast({"type": "sample_updated", "sample": updated.model_dump()})
    return {"sample": updated.model_dump()}


@app.get("/api/export")
async def api_export():
    """Export sample as MIDI file."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No sample loaded")

    sample_snapshot = current_sample
    log.info(f"Exporting sample as MIDI: '{sample_snapshot.name}'")

    midi_bytes = await asyncio.to_thread(sample_to_midi_file, sample_snapshot)
    b64 = base64.b64encode(midi_bytes).decode()

    filename = _sanitize_filename(sample_snapshot.name, "mid")
    log.info(f"  File: {filename} ({len(midi_bytes)} bytes)")

    return {
        "filename": filename,
        "data": b64,
    }


@app.get("/api/export/audio")
@app.post("/api/export/audio")
async def api_export_audio():
    """Export sample as WAV audio file (records from MONTAGE while playing)."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No sample loaded")

    player = get_player()
    if not player.is_connected():
        raise HTTPException(status_code=503, detail="MIDI not connected")

    sample_snapshot = current_sample
    audio = get_audio_capture()
    duration = sample_snapshot.duration_seconds

    log.info(f"Exporting sample as audio: '{sample_snapshot.name}' ({duration:.1f}s)")

    try:
        wav_bytes = await asyncio.to_thread(
            _record_sample_audio_sync,
            sample_snapshot,
            player,
            audio,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if wav_bytes is None:
        raise HTTPException(
            status_code=503,
            detail="Audio recording unavailable. Check if MONTAGE audio is connected.",
        )

    b64 = base64.b64encode(wav_bytes).decode()
    filename = _sanitize_filename(sample_snapshot.name, "wav")
    log.info(f"  Audio file: {filename} ({len(wav_bytes)} bytes)")

    return {
        "filename": filename,
        "data": b64,
    }


# --- Library endpoints ---


@app.post("/api/library/save", response_model=SaveToLibraryResponse)
async def api_library_save(request: SaveToLibraryRequest):
    """Save current sample to library (exports audio and uploads to Supabase)."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No sample loaded")

    try:
        safe_device_id = str(uuid.UUID(request.device_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid device_id: must be a valid UUID") from exc

    player = get_player()
    if not player.is_connected():
        raise HTTPException(status_code=503, detail="MIDI not connected")

    from .supabase import save_sample_metadata, upload_audio

    sample_snapshot = current_sample
    audio = get_audio_capture()
    duration = sample_snapshot.duration_seconds
    sample_id = str(uuid.uuid4())

    log.info(f"Saving to library: '{sample_snapshot.name}' ({duration:.1f}s)")

    try:
        wav_bytes = await asyncio.to_thread(
            _record_sample_audio_sync,
            sample_snapshot,
            player,
            audio,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if wav_bytes is None:
        raise HTTPException(
            status_code=503,
            detail="Audio recording unavailable. Check if MONTAGE audio is connected.",
        )

    try:
        audio_url = await asyncio.to_thread(upload_audio, safe_device_id, sample_id, wav_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.error(f"Failed to upload audio: {exc}")
        raise HTTPException(status_code=500, detail=f"Failed to upload audio: {exc}") from exc

    layers_json = [
        {"sound": layer.sound.value, "name": layer.name, "patch_name": layer.patch_name}
        for layer in sample_snapshot.layers
    ]

    metadata = {
        "id": sample_id,
        "device_id": safe_device_id,
        "name": sample_snapshot.name,
        "prompt": sample_snapshot.prompt,
        "key": sample_snapshot.key,
        "bpm": sample_snapshot.bpm,
        "bars": sample_snapshot.bars,
        "duration_seconds": sample_snapshot.duration_seconds,
        "audio_url": audio_url,
        "layers_json": layers_json,
    }

    try:
        result = await asyncio.to_thread(save_sample_metadata, metadata)
        log.info(f"Saved to library: {sample_id}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.error(f"Failed to save metadata: {exc}")
        raise HTTPException(status_code=500, detail=f"Failed to save metadata: {exc}") from exc

    return SaveToLibraryResponse(
        id=result["id"],
        audio_url=result["audio_url"],
        created_at=result["created_at"],
    )


@app.get("/api/library", response_model=LibraryListResponse)
async def api_library_list(
    device_id: str,
    limit: int = Query(default=20, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """List samples in library for a device."""
    from .supabase import get_samples

    try:
        samples_data, total = await asyncio.to_thread(get_samples, device_id, limit, offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.error(f"Failed to fetch library: {exc}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch library: {exc}") from exc

    samples = [
        LibrarySample(
            id=s["id"],
            name=s["name"],
            prompt=s.get("prompt"),
            key=s.get("key"),
            bpm=s.get("bpm"),
            bars=s.get("bars"),
            duration_seconds=s.get("duration_seconds"),
            audio_url=s["audio_url"],
            layers=s.get("layers_json"),
            created_at=s["created_at"],
        )
        for s in samples_data
    ]

    return LibraryListResponse(samples=samples, total=total)


@app.delete("/api/library/{sample_id}")
async def api_library_delete(sample_id: str, device_id: str):
    """Delete a sample from library."""
    from .supabase import delete_sample

    try:
        success = await asyncio.to_thread(delete_sample, sample_id, device_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.error(f"Failed to delete sample: {exc}")
        raise HTTPException(status_code=500, detail=f"Failed to delete: {exc}") from exc

    if not success:
        raise HTTPException(status_code=404, detail="Sample not found or not owned by you")

    log.info(f"Deleted from library: {sample_id}")
    return {"success": True}


# --- Step-by-step generation endpoints ---


@app.post("/api/session/start")
async def api_start_session(request: StartSessionRequest):
    """Start a new step-by-step session with initial settings."""
    log.info(f"Starting new session: '{request.prompt[:50]}...'")
    log.info(f"  Key: {request.key}, BPM: {request.bpm}, Bars: {request.bars}")

    sample = Sample(
        id=str(uuid.uuid4())[:8],
        name="New Sample",
        prompt=request.prompt,
        key=request.key,
        bpm=request.bpm,
        bars=request.bars,
        layers=[],
    )
    _set_current_sample(sample)

    await broadcast({"type": "sample_updated", "sample": sample.model_dump()})
    return {"sample": sample.model_dump()}


@app.post("/api/session/generate-layer")
async def api_generate_layer(request: GenerateLayerRequest):
    """Generate a single layer for the current session."""
    if current_sample is None:
        raise HTTPException(
            status_code=400,
            detail="No session started. Call /api/session/start first",
        )

    sample_snapshot = current_sample
    existing_same = next(
        (layer for layer in sample_snapshot.layers if layer.sound == request.sound),
        None,
    )
    existing_others = [
        layer for layer in sample_snapshot.layers if layer.sound != request.sound
    ]

    log.info(f"Generating {request.sound.value} layer...")

    try:
        layer = await asyncio.to_thread(
            generate_single_layer,
            sound_type=request.sound,
            prompt=sample_snapshot.prompt,
            key=sample_snapshot.key,
            bpm=sample_snapshot.bpm,
            bars=sample_snapshot.bars,
            existing_layers=existing_others if existing_others else None,
        )

        # Attach selected patch from current_patches, or preserve prior layer's patch
        layer = _attach_current_patch_to_layer(layer)
        if layer.patch_id is None and existing_same is not None and existing_same.patch_id:
            layer = layer.model_copy(
                update={
                    "patch_id": existing_same.patch_id,
                    "patch_name": existing_same.patch_name,
                }
            )

        base_sample = current_sample if current_sample is not None else sample_snapshot
        new_layers = [item for item in base_sample.layers if item.sound != request.sound]
        new_layers.append(layer)

        # Sort layers: pad, lead, bass (logical order)
        order = {SoundType.PAD: 0, SoundType.LEAD: 1, SoundType.BASS: 2}
        new_layers.sort(key=lambda item: order.get(item.sound, 99))

        updated = base_sample.model_copy(update={"layers": new_layers})
        _set_current_sample(updated)

        log.info(f"Layer added: {request.sound.value} - '{layer.name}'")
        await broadcast({"type": "sample_updated", "sample": updated.model_dump()})
        return {"sample": updated.model_dump(), "layer": layer.model_dump()}

    except Exception as exc:
        log.error(f"Layer generation failed: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/session/regenerate-layer")
async def api_regenerate_layer(request: GenerateLayerRequest):
    """Regenerate a layer (delete and create new)."""
    return await api_generate_layer(request)


class ImproveRequest(BaseModel):
    feedback: dict[str, str]  # {"pad": "make it more dramatic", "lead": "...", "bass": "..."}


@app.post("/api/session/improve")
async def api_improve_layers(request: ImproveRequest):
    """Improve layers based on user feedback."""
    if current_sample is None:
        raise HTTPException(status_code=400, detail="No session started")

    if not current_sample.layers:
        raise HTTPException(status_code=400, detail="No layers to improve")

    has_feedback = any(f.strip() for f in request.feedback.values())
    if not has_feedback:
        raise HTTPException(status_code=400, detail="No feedback provided")

    log.info(f"Improving layers with feedback: {request.feedback}")

    try:
        updated_sample = await asyncio.to_thread(
            improve_layers,
            current_sample,
            request.feedback,
        )
        _set_current_sample(updated_sample)

        log.info("Layers improved successfully")
        await broadcast({"type": "sample_updated", "sample": updated_sample.model_dump()})
        return {"sample": updated_sample.model_dump()}

    except Exception as exc:
        log.error(f"Layer improvement failed: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# --- Patch/Sound Selection Endpoints ---


@app.get("/api/patches")
async def api_get_patches(
    category: str | None = None,
    sub_category: str | None = None,
    search: str | None = None,
    sound_type: str | None = None,
    all_sounds: bool = False,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """Get available patches with optional filtering."""
    log.debug(
        f"Get patches: category={category}, search={search}, "
        f"sound_type={sound_type}, all_sounds={all_sounds}"
    )

    sound_type_enum = None
    if sound_type:
        try:
            sound_type_enum = SoundType(sound_type)
        except ValueError:
            log.debug(f"Ignoring unknown sound_type filter: {sound_type}")

    patches, total = get_patches(
        category=category,
        sub_category=sub_category,
        search=search,
        sound_type=sound_type_enum,
        all_sounds=all_sounds,
        limit=limit,
        offset=offset,
    )

    categories = get_categories()
    subcategories = get_subcategories(category=category)

    return {
        "patches": [p.model_dump() for p in patches],
        "total": total,
        "categories": [c.model_dump() for c in categories],
        "subcategories": subcategories,
    }


@app.get("/api/patches/categories")
async def api_get_patch_categories():
    """Get all patch categories with counts."""
    categories = get_categories()
    return {"categories": [c.model_dump() for c in categories]}


@app.post("/api/sound/{channel}/select")
async def api_select_sound(channel: str, request: SelectPatchRequest):
    """Select a patch for a channel (bass, pad, lead)."""
    try:
        sound_type = SoundType(channel)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid channel: {channel}. Must be bass, pad, or lead",
        ) from exc

    patch = get_patch_by_id(request.patch_id)
    if not patch:
        raise HTTPException(status_code=404, detail=f"Patch not found: {request.patch_id}")

    log.info(f"Selecting {channel} patch: {patch.name} (id={patch.id})")

    player = get_player()
    midi_applied = False
    if player.is_connected():
        midi_applied = await asyncio.to_thread(player.select_patch, sound_type, patch)

    current_patches[channel] = patch

    if current_sample is not None:
        new_layers = [
            layer.model_copy(update={"patch_id": patch.id, "patch_name": patch.name})
            if layer.sound == sound_type
            else layer
            for layer in current_sample.layers
        ]
        updated = current_sample.model_copy(update={"layers": new_layers})
        _set_current_sample(updated)
        await broadcast({"type": "sample_updated", "sample": updated.model_dump()})

    await broadcast(
        {
            "type": "patch_selected",
            "channel": channel,
            "patch": patch.model_dump(),
            "midi_applied": midi_applied,
        }
    )
    return {"patch": patch.model_dump(), "midi_applied": midi_applied}


@app.post("/api/sound/{channel}/preview")
async def api_preview_sound(channel: str, request: SelectPatchRequest):
    """Preview a patch by sending program change and playing a test phrase."""
    try:
        sound_type = SoundType(channel)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid channel: {channel}. Must be bass, pad, or lead",
        ) from exc

    patch = get_patch_by_id(request.patch_id)
    if not patch:
        raise HTTPException(status_code=404, detail=f"Patch not found: {request.patch_id}")

    log.info(f"Previewing {channel} patch: {patch.name}")

    player = get_player()
    if not player.is_connected():
        return {
            "status": "midi_offline",
            "patch": patch.model_dump(),
            "midi_applied": False,
        }

    await asyncio.to_thread(player.preview_patch, sound_type, patch)
    return {
        "status": "previewed",
        "patch": patch.model_dump(),
        "midi_applied": True,
    }


@app.get("/api/sounds/current")
async def api_get_current_sounds():
    """Get currently selected sounds for all channels."""
    return {
        "bass": current_patches["bass"].model_dump() if "bass" in current_patches else None,
        "pad": current_patches["pad"].model_dump() if "pad" in current_patches else None,
        "lead": current_patches["lead"].model_dump() if "lead" in current_patches else None,
    }


# --- WebSocket for real-time communication ---


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket for real-time updates and control."""
    await websocket.accept()
    connected_clients.append(websocket)
    log.info(f"WebSocket client connected ({len(connected_clients)} total)")

    try:
        if current_sample is not None:
            await websocket.send_json(
                {
                    "type": "sample_updated",
                    "sample": current_sample.model_dump(),
                }
            )

        while True:
            try:
                data = await websocket.receive_json()
            except (ValueError, json.JSONDecodeError):
                await websocket.send_json({"type": "error", "detail": "Invalid JSON message"})
                continue

            if not isinstance(data, dict):
                await websocket.send_json(
                    {"type": "error", "detail": "Message must be a JSON object"}
                )
                continue

            msg_type = data.get("type")
            log.debug(f"WebSocket message: {msg_type}")

            try:
                if msg_type == "play":
                    layers = data.get("layers")
                    if layers is not None and (
                        not isinstance(layers, list)
                        or not all(isinstance(item, str) for item in layers)
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail="layers must be a list of layer sound names",
                        )
                    await api_play(layers)

                elif msg_type == "stop":
                    await api_stop()

                elif msg_type == "generate":
                    prompt = data.get("prompt", "")
                    bpm = data.get("bpm")
                    bars = data.get("bars")
                    await api_generate(GenerateRequest(prompt=prompt, bpm=bpm, bars=bars))
            except HTTPException as exc:
                await websocket.send_json(
                    {
                        "type": "error",
                        "detail": exc.detail,
                        "status_code": exc.status_code,
                    }
                )
            except ValidationError as exc:
                await websocket.send_json({"type": "error", "detail": str(exc)})

    except WebSocketDisconnect:
        log.info("WebSocket client disconnected")
    except (RuntimeError, OSError) as exc:
        log.error(f"WebSocket error: {exc}")
    finally:
        if websocket in connected_clients:
            connected_clients.remove(websocket)
        log.info(f"WebSocket clients remaining: {len(connected_clients)}")
        if not connected_clients:
            player = get_player()
            await asyncio.to_thread(player.stop)


# --- WebSocket for audio streaming ---


@app.websocket("/ws/audio")
async def audio_websocket(websocket: WebSocket):
    """WebSocket for streaming audio from M8X."""
    await websocket.accept()
    log.info("Audio WebSocket client connected")

    audio = get_audio_capture()
    loop = asyncio.get_running_loop()
    audio_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)
    throttle_event = threading.Event()
    disconnect_event = asyncio.Event()
    client_buffer_ms: float = 0.0
    recv_task: asyncio.Task | None = None
    disconnect_task: asyncio.Task | None = None
    retained = False

    low_water_ms = 80.0
    high_water_ms = 160.0

    def _enqueue_audio(data: bytes) -> None:
        if throttle_event.is_set():
            return

        if audio_queue.full():
            try:
                audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                return

        try:
            audio_queue.put_nowait(data)
        except asyncio.QueueFull:
            log.debug("Audio queue full while enqueuing chunk")

    def audio_callback(data: bytes) -> None:
        try:
            loop.call_soon_threadsafe(_enqueue_audio, data)
        except RuntimeError:
            log.debug("Audio callback skipped after event loop closed")

    audio.add_callback(audio_callback)

    retained = await asyncio.to_thread(audio.retain_capture)
    if retained:
        log.info("Audio capture retained for WebSocket consumer")
    else:
        log.warning("Failed to retain/start audio capture for WebSocket consumer")

    try:
        await websocket.send_json(
            {
                "type": "audio_config",
                "sample_rate": audio.config.sample_rate,
                "channels": audio.config.output_channels,
                "chunk_frames": audio.config.chunk_frames,
                "bytes_per_sample": 2,
                "sample_format": "s16le",
                "interleaved": True,
                "stream_version": 1,
            }
        )

        async def receive_control() -> None:
            nonlocal client_buffer_ms, low_water_ms, high_water_ms
            try:
                while True:
                    msg = await websocket.receive_json()
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("type") != "buffer_status":
                        continue

                    try:
                        client_buffer_ms = float(msg.get("buffer_ms", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        continue

                    try:
                        target_ms = float(msg.get("target_ms", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        target_ms = 0.0

                    if target_ms > 0:
                        low_water_ms = max(40.0, target_ms - 15.0)
                        high_water_ms = max(low_water_ms + 40.0, target_ms + 50.0)

                    if client_buffer_ms > high_water_ms:
                        throttle_event.set()
                    elif client_buffer_ms < low_water_ms:
                        throttle_event.clear()
            except WebSocketDisconnect:
                log.debug("Audio WebSocket control receiver disconnected")
            except (RuntimeError, OSError, ValueError, json.JSONDecodeError) as exc:
                log.debug(f"Audio WebSocket control receiver stopped: {exc}")
            finally:
                disconnect_event.set()

        recv_task = asyncio.create_task(receive_control())
        disconnect_task = asyncio.create_task(disconnect_event.wait())

        while not disconnect_event.is_set():
            try:
                data = audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                get_task = asyncio.create_task(audio_queue.get())
                done, _ = await asyncio.wait(
                    {get_task, disconnect_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if disconnect_task in done:
                    if not get_task.done():
                        get_task.cancel()
                        await asyncio.gather(get_task, return_exceptions=True)
                    break
                data = get_task.result()

            if throttle_event.is_set():
                continue

            try:
                await websocket.send_bytes(data)
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                log.debug(f"Audio WebSocket send loop ended: {exc}")
                break

    except WebSocketDisconnect:
        log.info("Audio WebSocket client disconnected")
    finally:
        disconnect_event.set()
        if disconnect_task is not None and not disconnect_task.done():
            disconnect_task.cancel()
            await asyncio.gather(disconnect_task, return_exceptions=True)
        if recv_task is not None:
            if not recv_task.done():
                recv_task.cancel()
            await asyncio.gather(recv_task, return_exceptions=True)
        audio.remove_callback(audio_callback)
        if retained:
            await asyncio.to_thread(audio.release_capture)


@app.websocket("/ws/rtc")
async def rtc_websocket(websocket: WebSocket):
    """WebRTC signaling endpoint for audio streaming."""
    await websocket.accept()

    if not AIORTC_AVAILABLE:
        await websocket.send_json(
            {"type": "error", "reason": f"aiortc unavailable: {AIORTC_IMPORT_ERROR}"}
        )
        await websocket.close()
        return

    if os.getenv("JUNO_RTC_ENABLED", "1").strip() not in ("1", "true", "True"):
        await websocket.send_json({"type": "error", "reason": "WebRTC disabled on server"})
        await websocket.close()
        return

    ice_servers = _parse_ice_servers(os.getenv("JUNO_RTC_ICE_SERVERS"))
    config = RTCConfiguration(iceServers=ice_servers) if ice_servers else None
    pc = RTCPeerConnection(configuration=config) if config else RTCPeerConnection()
    rtc_peers.add(pc)
    audio = get_audio_capture()
    loop = asyncio.get_running_loop()
    track = JunoAudioTrack(audio, loop)
    retained = False

    retained = await asyncio.to_thread(audio.retain_capture)
    if retained:
        log.info("Audio capture retained for WebRTC consumer")
    else:
        log.warning("Failed to retain/start audio capture for WebRTC consumer")

    pc.addTrack(track)

    try:
        while True:
            try:
                msg = await websocket.receive_json()
            except (ValueError, json.JSONDecodeError) as exc:
                log.warning(f"Invalid WebRTC signaling JSON: {exc}")
                continue

            if not isinstance(msg, dict):
                continue

            msg_type = msg.get("type")
            if msg_type == "offer":
                sdp = msg.get("sdp")
                if not sdp:
                    continue
                offer = RTCSessionDescription(sdp=sdp, type="offer")
                await pc.setRemoteDescription(offer)
                answer = await pc.createAnswer()
                await pc.setLocalDescription(answer)
                await websocket.send_json(
                    {
                        "type": "answer",
                        "sdp": pc.localDescription.sdp,
                    }
                )
            elif msg_type == "candidate":
                candidate_sdp = msg.get("candidate")
                if not candidate_sdp:
                    continue
                try:
                    candidate = candidate_from_sdp(candidate_sdp)
                    candidate.sdpMid = msg.get("sdpMid")
                    candidate.sdpMLineIndex = msg.get("sdpMLineIndex")
                    await pc.addIceCandidate(candidate)
                except (ValueError, RuntimeError, TypeError) as exc:
                    log.warning(f"WebRTC ICE candidate error: {exc}")
            elif msg_type == "close":
                break
    except WebSocketDisconnect:
        log.debug("WebRTC signaling client disconnected")
    except (RuntimeError, OSError, ValueError) as exc:
        log.warning(f"WebRTC signaling error: {exc}")
    finally:
        try:
            await pc.close()
        except (RuntimeError, OSError) as exc:
            log.debug(f"Error closing RTCPeerConnection: {exc}")
        rtc_peers.discard(pc)
        try:
            track.stop()
        except (RuntimeError, ValueError) as exc:
            log.debug(f"Error stopping JunoAudioTrack: {exc}")
        if retained:
            await asyncio.to_thread(audio.release_capture)


# Mount built frontend only when present, after all API and WebSocket routes
WEB_DIST_DIR = Path(__file__).resolve().parent.parent / "web" / "dist"
if (WEB_DIST_DIR / "index.html").is_file():
    app.mount("/", StaticFiles(directory=str(WEB_DIST_DIR), html=True), name="web")


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("JUNO_HOST", "0.0.0.0")
    port = int(os.getenv("JUNO_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
