# nora-voice

tiny-voca Levantine TTS over HTTP, ONNX only (no PyTorch).

- `GET /health` → `{ok, voice, voices, sample_rate, load_seconds}`
- `POST /say` with `{"text": "…", "voice": "lv_female", "speed": 1.0}` → `audio/wav` (24 kHz, mono, PCM16),
  with `X-Audio-Seconds` and `X-Synth-Seconds` response headers.

Same model and voice as the phone: `onnx/model.onnx` sha256
`bb1be0bd7bac8fc0ad43a1d3cf7b55886640c618e9b0dea6bfa20a1444fc410f`.

Build-time pre-fetch: the model repo and the CATT diacritizer are baked into the image,
so the first request after a cold start is not slower than the rest.
