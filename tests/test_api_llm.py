"""Tests for server.llm, server.llm_providers, server.supabase, and server.app."""
from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace

import mido
import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import llm, llm_providers, supabase
from server.models import Layer, Note, Sample, SoundType


def test_llm_provider_switch_resets_model_and_validates() -> None:
    original = llm_providers.get_config()
    try:
        llm_providers.set_config(provider="anthropic", model="claude-sonnet-4-5-20250929")
        assert llm_providers.get_config().model == "claude-sonnet-4-5-20250929"

        # Switching provider without model resets stale Claude model to None
        llm_providers.set_config(provider="openai", model=None)
        cfg = llm_providers.get_config()
        assert cfg.provider == llm_providers.Provider.OPENAI
        assert cfg.model is None
        assert cfg.get_model() == llm_providers.DEFAULT_MODELS[llm_providers.Provider.OPENAI]

        # Mismatched provider/model is rejected
        with pytest.raises(ValueError, match="not available"):
            llm_providers.set_config(provider="openai", model="claude-sonnet-4-5-20250929")
    finally:
        llm_providers.set_config(provider=original.provider.value, model=original.model)


def test_openai_reasoning_model_omits_temperature(monkeypatch) -> None:
    import openai

    captured_kwargs: dict = {}

    class _FakeResponses:
        def create(self, **kwargs):
            captured_kwargs.update(kwargs)
            return SimpleNamespace(
                output=[
                    SimpleNamespace(
                        type="message",
                        content=[SimpleNamespace(type="output_text", text='{"ok": true}')],
                    )
                ],
                model="o3",
                usage=None,
            )

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.responses = _FakeResponses()

    monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)
    provider = llm_providers.OpenAIProvider()
    cfg = llm_providers.LLMConfig(provider=llm_providers.Provider.OPENAI, model="o3", temperature=0.9)
    out = provider.complete("sys", "user", cfg)
    assert out.content == '{"ok": true}'
    assert "temperature" not in captured_kwargs
    assert captured_kwargs["model"] == "o3"


def test_llm_genre_detection_json_extraction_and_config_wiring(monkeypatch) -> None:
    assert llm._detect_genre("Smoky blues shuffle in A minor") == "blues"
    assert llm._detect_genre("Groovy funk bassline") == "funk"
    assert llm._detect_genre("Dreamy indie guitar chords") == "indie"
    assert llm._detect_genre("Retro 80s synthwave arpeggios") == "synthwave"
    # Word boundaries prevent false substring hits ("popular" != "pop", "trapped" != "rap")
    assert llm._detect_genre("A popular trapped ambient piece") == "ambient"

    # Prose before JSON and truncated JSON stack repair
    extracted = llm.extract_json('Here is your music:\n{"name": "test", "notes": [{"pitch": "C4"}]} trailing text')
    assert json.loads(extracted)["name"] == "test"

    repaired = llm.repair_truncated_json('{"name": "pad", "notes": [{"pitch": ["C4", "E4"], "start": 0, "duration": 4')
    parsed = json.loads(repaired)
    assert parsed["name"] == "pad"
    assert parsed["notes"][0]["pitch"] == ["C4", "E4"]

    # Verify generate_single_layer uses active global get_config()
    original = llm_providers.get_config()
    seen_models: list[str] = []

    def fake_complete(system: str, user: str, config: llm_providers.LLMConfig | None = None):
        assert config is not None
        seen_models.append(config.get_model())
        return llm_providers.LLMResponse(
            content=json.dumps(
                {
                    "name": "Warm Pad",
                    "notes": [{"pitch": ["D3", "A3", "C4", "E4"], "start": 0, "duration": 4, "velocity": 72}],
                }
            ),
            model=config.get_model(),
        )

    try:
        llm_providers.set_config(provider="anthropic", model="claude-haiku-4-5-20251001")
        monkeypatch.setattr(llm, "complete", fake_complete)
        layer = llm.generate_single_layer(SoundType.PAD, "Blade Runner pad", key="D minor", bpm=88, bars=4)
        assert seen_models == ["claude-haiku-4-5-20251001"]
        assert layer.sound == SoundType.PAD
        assert len(layer.notes) == 1
    finally:
        llm_providers.set_config(provider=original.provider.value, model=original.model)


def test_improve_layers_passes_existing_notes_and_preserves_metadata(monkeypatch) -> None:
    captured_user_prompt: list[str] = []

    def fake_complete(system: str, user: str, config: llm_providers.LLMConfig | None = None):
        captured_user_prompt.append(user)
        return llm_providers.LLMResponse(
            content=json.dumps(
                {
                    "layers": [
                        {
                            "sound": "lead",
                            "name": "Brighter Lead",
                            "notes": [{"pitch": "A5", "start": 0.5, "duration": 1.5, "velocity": 95}],
                        }
                    ]
                }
            ),
            model="test-model",
        )

    monkeypatch.setattr(llm, "complete", fake_complete)

    sample = Sample(
        id="imp-1",
        name="Original",
        prompt="Cinematic synth swells",
        key="D minor",
        bpm=92,
        time_signature=(4, 4),
        bars=4,
        layers=[
            Layer(
                id="pad-1",
                name="Pad",
                sound=SoundType.PAD,
                patch_id="perf-0771",
                patch_name="Warm Pad",
                notes=[Note(pitch=["D3", "A3", "C4", "E4"], start=0.0, duration=4.0, velocity=70)],
            ),
            Layer(
                id="lead-1",
                name="Lead",
                sound=SoundType.LEAD,
                patch_id="perf-0644",
                patch_name="Saw Lead",
                notes=[Note(pitch="D5", start=0.5, duration=1.5, velocity=85)],
            ),
        ],
    )

    updated = llm.improve_layers(sample, {SoundType.LEAD: "Raise the melody higher"})
    assert captured_user_prompt
    prompt_text = captured_user_prompt[0]
    assert "D5" in prompt_text
    assert "D3" in prompt_text
    assert "Cinematic synth swells" in prompt_text
    assert updated.prompt == "Cinematic synth swells"
    assert updated.key == "D minor"
    lead = next(layer for layer in updated.layers if layer.sound == SoundType.LEAD)
    assert lead.patch_id == "perf-0644"
    assert lead.patch_name == "Saw Lead"


def test_supabase_rejects_path_traversal_device_id() -> None:
    with pytest.raises(ValueError, match="UUID"):
        supabase.upload_audio("../etc/passwd", "11111111-1111-1111-1111-111111111111", b"RIFF")


def test_fastapi_endpoints_health_patches_export_cors_and_mute() -> None:
    client = TestClient(app_module.app)

    # Health check returns complete offline-safe fields (no Linux hw:2,0 fallback on macOS)
    health = client.get("/api/health")
    assert health.status_code == 200
    hdata = health.json()
    assert hdata["status"] == "ok"
    assert hdata["audio_device"] != "hw:2,0"
    assert "llm_provider" in hdata
    assert "llm_model" in hdata
    assert "rtc_available" in hdata

    # CORS allows localhost dev port and blocks unanchored spoofed vercel domain
    ok_cors = client.get("/api/health", headers={"Origin": "http://127.0.0.1:18201"})
    assert ok_cors.headers.get("access-control-allow-origin") == "http://127.0.0.1:18201"
    bad_cors = client.get("/api/health", headers={"Origin": "https://juno.vercel.app.evil.com"})
    assert "access-control-allow-origin" not in bad_cors.headers

    # Patches endpoint returns accurate Pad/Choir count
    patches_resp = client.get("/api/patches", params={"sound_type": "pad", "limit": 5})
    assert patches_resp.status_code == 200
    pdata = patches_resp.json()
    cat_map = {c["name"]: c["count"] for c in pdata["categories"]}
    assert cat_map["Pad/Choir"] == 425
    assert cat_map["Drum / Perc"] == 206

    # Mute preserves layer/sample metadata and MIDI export produces valid SMF
    prev_sample = app_module.current_sample
    try:
        app_module.current_sample = Sample(
            id="api-test",
            name="Studio Test",
            prompt="Lush synth pads",
            key="D minor",
            bpm=90,
            time_signature=(3, 4),
            bars=2,
            layers=[
                Layer(
                    id="pad-1",
                    name="Pad",
                    sound=SoundType.PAD,
                    portamento=True,
                    portamento_time=52,
                    patch_id="perf-0771",
                    patch_name="Warm Pad",
                    notes=[Note(pitch=["D3", "A3", "C4"], start=0.0, duration=3.0, velocity=75)],
                )
            ],
        )

        mute_resp = client.post("/api/layer/pad-1/mute")
        assert mute_resp.status_code == 200
        assert app_module.current_sample.prompt == "Lush synth pads"
        assert app_module.current_sample.time_signature == (3, 4)
        layer_after = app_module.current_sample.layers[0]
        assert layer_after.muted is True
        assert layer_after.portamento is True
        assert layer_after.patch_id == "perf-0771"

        # Unmute and export MIDI
        unmute_resp = client.post("/api/layer/pad-1/mute", params={"muted": False})
        assert unmute_resp.status_code == 200
        assert app_module.current_sample.layers[0].muted is False
        export_resp = client.get("/api/export")
        assert export_resp.status_code == 200
        raw_midi = base64.b64decode(export_resp.json()["data"])
        mid = mido.MidiFile(file=io.BytesIO(raw_midi))
        assert mid.type == 1
        assert len(mid.tracks) == 2

        # Offline patch select & preview return graceful midi_applied=False
        sel_resp = client.post("/api/sound/pad/select", json={"patch_id": "perf-0771"})
        assert sel_resp.status_code == 200
        assert sel_resp.json()["midi_applied"] is False

        prev_resp = client.post("/api/sound/pad/preview", json={"patch_id": "perf-0771"})
        assert prev_resp.status_code == 200
        assert prev_resp.json()["midi_applied"] is False
    finally:
        app_module.current_sample = prev_sample
