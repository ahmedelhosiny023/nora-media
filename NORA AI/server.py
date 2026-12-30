"""nora-voice: tiny-voca Levantine TTS over HTTP (ONNX, no PyTorch)."""
import io
import os
import sys
import threading
import time
from pathlib import Path

BASE = Path(os.environ.get("TINYVOCA_DIR", str(Path(__file__).resolve().parent / "model")))
os.environ.setdefault("DIZIONE_DATA", str(BASE / "phonemizer"))
sys.path.insert(0, str(BASE / "code"))

import soundfile as sf
import tiny_voca_neural_onnx as tvo
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

DEFAULT_VOICE = os.environ.get("TINYVOCA_VOICE", "lv_female")
MAX_CHARS = int(os.environ.get("TINYVOCA_MAX_CHARS", "1200"))
TOKEN = os.environ.get("NORA_VOICE_TOKEN", "").strip()

t_load = time.time()
tts = tvo.load(str(BASE / "onnx" / "model.onnx"))
tvo.speak(tts, "أهلين.", DEFAULT_VOICE)  # warm-up: loads CATT + warms onnxruntime
LOAD_SECONDS = round(time.time() - t_load, 2)
LOCK = threading.Lock()

app = FastAPI(title="nora-voice", version="1.0")


class SayBody(BaseModel):
    text: str
    voice: str | None = None
    speed: float = 1.0


@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "nora-voice",
        "model": "oddadmix/tiny-voca-neural-levantine-code-switching (ONNX)",
        "voice": DEFAULT_VOICE,
        "voices": list(tts.voices),
        "sample_rate": 24000,
        "load_seconds": LOAD_SECONDS,
        "auth": bool(TOKEN),
    }


def check_token(authorization):
    if not TOKEN:
        return
    if not authorization or authorization.strip() != "Bearer " + TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized", headers={"WWW-Authenticate": "Bearer"})


@app.post("/say")
def say(body: SayBody, authorization: str | None = Header(default=None)):
    check_token(authorization)
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is empty")
    text = text[:MAX_CHARS]
    voice = body.voice or DEFAULT_VOICE
    if voice not in tts.voices:
        raise HTTPException(status_code=400, detail="voice must be one of %s" % ", ".join(tts.voices))
    speed = min(max(float(body.speed or 1.0), 0.7), 1.4)
    started = time.time()
    with LOCK:
        audio = tvo.speak(tts, text, voice, speed=speed)
    took = time.time() - started
    buf = io.BytesIO()
    sf.write(buf, audio, 24000, format="WAV", subtype="PCM_16")
    audio_seconds = round(audio.size / 24000.0, 2)
    return Response(
        content=buf.getvalue(),
        media_type="audio/wav",
        headers={
            "X-Audio-Seconds": str(audio_seconds),
            "X-Synth-Seconds": "%.3f" % took,
            "X-Voice": voice,
            "Cache-Control": "no-store",
        },
    )
