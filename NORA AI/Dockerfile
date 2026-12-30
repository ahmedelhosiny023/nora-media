# nora-voice — tiny-voca Levantine TTS (ONNX, no PyTorch)
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TINYVOCA_DIR=/app/model \
    TINYVOCA_VOICE=lv_female

RUN apt-get update && apt-get install -y --no-install-recommends libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-fetch everything heavy at build time: the model repo (front end + ONNX graph +
# English/French data) and the CATT diacritizer (85.9 MB, extracted into site-packages
# on first use). Nothing is downloaded at request time.
RUN python - <<'PY'
from huggingface_hub import snapshot_download
snapshot_download(
    "oddadmix/tiny-voca-neural-levantine-code-switching",
    local_dir="/app/model",
    allow_patterns=["code/*", "onnx/*", "phonemizer/*", "espeak-ng-data/*",
                    "fr_lexicon.jsonl", "config.json", "LICENSE*"],
)
import os, sys
os.environ["DIZIONE_DATA"] = "/app/model/phonemizer"
sys.path.insert(0, "/app/model/code")
import tiny_voca_neural_onnx as tvo
tts = tvo.load("/app/model/onnx/model.onnx")
tvo.speak(tts, "أهلين.", "lv_female")   # downloads + extracts CATT into the image
PY

COPY server.py .
EXPOSE 8080
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}"]
