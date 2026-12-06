# Voice Capability Exchange Contract (`v1`)

> Defines the interchange contract between **`voice-agent-lab`** (external multi-model experimentation workbench) and **`sisyphus`** (Marcus runtime, `model_providers.json`, `model_settings.json`, and Rust `model-gateway`).

## 1. Purpose & Boundary

- **`voice-agent-lab`** owns comparative model evaluation, raw adapter experimentation, and asset export (`manifest.json` + reference audio/smoke scripts).
- **`sisyphus`** owns production runtime pooling, voice/provider selection, hedged failover (`model-gateway`), and live conversation quality.
- Exporting a verified `voice-capability-*` manifest from `voice-agent-lab` and posting it to `POST /api/model-providers/import-capability` promotes that tested capability into `sisyphus`'s active pool without manually editing JSON files.

## 2. Manifest Schema (`schema_version: 1`)

Matches the manifest format exported by `voice-agent-lab` (verified in `docs/minimax/voice-capability-1784391256/manifest.json` and `docs/zhipu/voice-capability-1784645068/manifest.json`):

```json
{
  "schema_version": 1,
  "adapter_id": "minimax.speech-2.8-hd",
  "provider": "minimax",
  "model": "speech-2.8-hd",
  "kind": "tts",
  "api_key_env": "MINIMAX_API_KEY",
  "auth_required": true,
  "transport": {
    "protocol": "websocket",
    "url": "wss://api.minimaxi.com/ws/v1/t2a_v2",
    "mode": "stream"
  },
  "parameters": {
    "voice_id": "male-qn-badao-jingpin",
    "speed": 1,
    "language_boost": "Chinese"
  }
}
```

### Field Requirements

| Field | Required | Allowed Values / Type | Notes |
|---|---|---|---|
| `schema_version` | Yes | `1` (integer) | Reject any other version with HTTP 400 |
| `kind` | Yes | `"tts"` or `"asr"` | Maps to `speech` or `transcription` |
| `provider` | Yes | Member of `CAPABILITY_PROVIDERS[capability]` | Must be non-empty supported cloud provider id |
| `model` | Yes | Non-empty string | Target model id under `cloud.<capability>.model` |
| `adapter_id` | No | String | Informational provenance from `voice-agent-lab` |
| `api_key_env` | No | String (e.g. `"MINIMAX_API_KEY"`) | Checked in runtime environment / `Settings` |
| `parameters` | No | JSON object | Extracted into `model_settings.json` (see §3) |

## 3. Runtime Mapping Rules

1. **Capability & Pool Promotion (`model_providers.json`)**:
   - `kind == "tts"` → `cloud.speech`; `kind == "asr"` → `cloud.transcription`.
   - Sets `provider` and `model` on that capability.
   - Promotes `provider` to index `0` of `priority`, preserving all existing deduplicated backup providers in order (so hedged failover never loses backup pools).
2. **Parameter Extraction (`model_settings.json`)**:
   - For `"tts"` (`cloud:speech`):
     - `parameters.voice_id` or `parameters.voice` (non-empty `str`) → `"voice"`
     - `parameters.speed` (`int` or `float`, not `bool`) → `"speed"`
     - `parameters.instructions` (non-empty `str`) → `"instructions_template"`
   - For `"asr"` (`cloud:transcription`):
     - `parameters.language` (non-empty `str`) → `"language_hint"`
3. **Gateway Hot-Reload**:
   - After saving `model_providers.json`, `POST /api/model-providers/import-capability` triggers `POST /v1/pool/reload` on Rust `model-gateway` (when `MODEL_GATEWAY_ENABLED=true`).
4. **Credential Reporting**:
   - `api_key_configured` reflects whether the provider already has credentials configured in `Settings` (or non-empty `os.environ[api_key_env]`), without echoing secret values.
