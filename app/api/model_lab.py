"""Model Lab schema, settings, presets, preview, and voice library routes."""

from __future__ import annotations

import json as json_module
import secrets

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response

from app.config import load_settings
from app.model_adapters import Capability, list_adapters_async
from app.model_lab_preview import (
    PreviewError,
    preview_chain,
    preview_speech,
    preview_text,
    preview_transcription,
)
from app.model_presets import (
    BuiltinPresetError,
    PresetNotFoundError,
    create_preset,
    delete_preset,
    list_presets,
    update_preset,
)
from app.model_settings import (
    apply_partial_update,
    load_model_settings,
    save_model_settings,
)
from app.voice_library import (
    VoiceExistsError,
    VoiceNotFoundError,
    VoiceValidationError,
    create_voice,
    delete_voice,
    list_voices,
)

router = APIRouter()

_CAPABILITIES: tuple[Capability, ...] = ("text", "speech", "transcription")

# One-shot audio stash for chain preview endpoint (capped at 8 entries).
_chain_audio_stash: dict[str, bytes] = {}


def _stash_chain_audio(audio_bytes: bytes) -> str:
    """Store audio bytes and return a one-time token to retrieve them."""
    if len(_chain_audio_stash) >= 8:
        oldest_token = next(iter(_chain_audio_stash))
        del _chain_audio_stash[oldest_token]
    token = secrets.token_urlsafe(16)
    _chain_audio_stash[token] = audio_bytes
    return token


def _pop_chain_audio(token: str) -> bytes | None:
    """Retrieve and delete audio by token. Returns None if token not found."""
    return _chain_audio_stash.pop(token, None)


@router.get("/api/model-lab/schema")
async def get_model_lab_schema() -> dict:
    settings = load_settings()
    return {
        capability: {"adapters": [a.to_dict() for a in await list_adapters_async(capability, settings)]}
        for capability in _CAPABILITIES
    }


@router.get("/api/model-lab/values")
async def get_model_lab_values() -> dict:
    return load_model_settings()


@router.put("/api/model-lab/values")
async def put_model_lab_values(request: dict) -> dict:
    current = load_model_settings()
    updated = apply_partial_update(current, request)
    save_model_settings(updated)
    return updated


@router.post("/api/model-lab/preview/text")
async def post_model_lab_preview_text(request: dict) -> dict:
    adapter_id = request.get("adapter_id")
    values = request.get("values") or {}
    input_text = request.get("input_text") or ""
    if not isinstance(adapter_id, str) or not adapter_id:
        raise HTTPException(status_code=400, detail="'adapter_id' is required.")
    if not isinstance(values, dict):
        raise HTTPException(status_code=400, detail="'values' must be an object.")

    settings = load_settings()
    try:
        output_text, timing = await preview_text(
            adapter_id=adapter_id, values=values, input_text=input_text, settings=settings
        )
    except (PreviewError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"output_text": output_text, "timing": timing}


@router.post("/api/model-lab/preview/speech")
async def post_model_lab_preview_speech(request: dict):
    adapter_id = request.get("adapter_id")
    values = request.get("values") or {}
    input_text = request.get("input_text") or ""
    if not isinstance(adapter_id, str) or not adapter_id:
        raise HTTPException(status_code=400, detail="'adapter_id' is required.")
    if not isinstance(values, dict):
        raise HTTPException(status_code=400, detail="'values' must be an object.")

    settings = load_settings()
    try:
        wav_bytes, timing = await preview_speech(
            adapter_id=adapter_id, values=values, input_text=input_text, settings=settings
        )
    except (PreviewError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={
            "X-Preview-Total-Ms": str(timing["total_ms"]),
            "X-Preview-Audio-Ms": str(timing["audio_ms"]),
        },
    )


@router.post("/api/model-lab/preview/transcription")
async def post_model_lab_preview_transcription(
    adapter_id: str = Form(...),
    values: str = Form("{}"),
    audio: UploadFile = File(...),
) -> dict:
    try:
        parsed_values = json_module.loads(values) if values else {}
    except json_module.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"'values' is not valid JSON: {exc}") from exc
    if not isinstance(parsed_values, dict):
        raise HTTPException(status_code=400, detail="'values' must decode to a JSON object.")

    audio_bytes = await audio.read()
    settings = load_settings()
    try:
        transcript, timing = await preview_transcription(
            adapter_id=adapter_id, values=parsed_values, audio_wav_bytes=audio_bytes, settings=settings
        )
    except (PreviewError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"transcript": transcript, "timing": timing}


@router.post("/api/model-lab/preview/chain")
async def post_model_lab_preview_chain(
    stt_adapter_id: str = Form(...),
    llm_adapter_id: str = Form(...),
    tts_adapter_id: str = Form(...),
    values: str = Form("{}"),
    audio: UploadFile = File(...),
) -> dict:
    try:
        parsed_values = json_module.loads(values) if values else {}
    except json_module.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"'values' is not valid JSON: {exc}") from exc
    if not isinstance(parsed_values, dict):
        raise HTTPException(status_code=400, detail="'values' must decode to a JSON object.")

    audio_bytes = await audio.read()
    settings = load_settings()
    try:
        result_dict, wav_bytes = await preview_chain(
            stt_adapter_id=stt_adapter_id,
            llm_adapter_id=llm_adapter_id,
            tts_adapter_id=tts_adapter_id,
            values=parsed_values,
            audio_wav_bytes=audio_bytes,
            settings=settings,
        )
    except (PreviewError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    audio_token = _stash_chain_audio(wav_bytes)
    result_dict["audio_token"] = audio_token
    return result_dict


@router.get("/api/model-lab/preview/chain/audio/{token}")
async def get_model_lab_preview_chain_audio(token: str):
    wav_bytes = _pop_chain_audio(token)
    if not wav_bytes:
        raise HTTPException(status_code=404, detail="Audio token not found or already fetched.")
    return Response(content=wav_bytes, media_type="audio/wav")


@router.get("/api/model-lab/presets")
async def get_model_lab_presets(capability: str = "") -> dict:
    if not capability or capability not in ("text", "speech"):
        raise HTTPException(
            status_code=400,
            detail="'capability' query param is required and must be 'text' or 'speech'",
        )
    try:
        presets = list_presets(capability)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"presets": presets}


@router.post("/api/model-lab/presets")
async def post_model_lab_presets(request: dict):
    capability = request.get("capability")
    name = request.get("name")
    values = request.get("values")

    if not capability or capability not in ("text", "speech"):
        raise HTTPException(
            status_code=400,
            detail="'capability' is required and must be 'text' or 'speech'",
        )
    if not name or not isinstance(name, str):
        raise HTTPException(status_code=400, detail="'name' must be a non-empty string")
    if not isinstance(values, dict):
        raise HTTPException(status_code=400, detail="'values' must be a JSON object")

    try:
        preset = create_preset(capability, name, values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(content=preset, status_code=201)


@router.put("/api/model-lab/presets/{preset_id}")
async def put_model_lab_presets(preset_id: str, request: dict) -> dict:
    name = request.get("name")
    values = request.get("values")
    if name is None and values is None:
        raise HTTPException(
            status_code=400,
            detail="Request body must include at least one of 'name' or 'values'",
        )
    try:
        preset = update_preset(preset_id, name=name, values=values)
    except BuiltinPresetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PresetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return preset


@router.delete("/api/model-lab/presets/{preset_id}")
async def delete_model_lab_presets(preset_id: str) -> dict:
    try:
        delete_preset(preset_id)
    except BuiltinPresetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PresetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/api/model-lab/voices")
async def get_model_lab_voices() -> dict:
    return {"voices": list_voices()}


@router.post("/api/model-lab/voices")
async def post_model_lab_voices(
    name: str = Form(None),
    ref_text: str = Form(None),
    audio: UploadFile = File(...),
    language: str = Form(None),
):
    if not name:
        raise HTTPException(status_code=400, detail="'name' is required and must be non-empty.")
    if not ref_text:
        raise HTTPException(status_code=400, detail="'ref_text' is required and must be non-empty.")

    audio_bytes = await audio.read()
    try:
        voice = create_voice(
            name=name,
            ref_text=ref_text,
            wav_bytes=audio_bytes,
            language=language,
        )
    except (ValueError, VoiceValidationError, VoiceExistsError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(content=voice, status_code=201)


@router.delete("/api/model-lab/voices/{voice_id}")
async def delete_model_lab_voices(voice_id: str) -> dict:
    try:
        delete_voice(voice_id)
    except VoiceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True}
