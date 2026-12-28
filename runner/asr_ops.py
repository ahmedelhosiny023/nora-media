"""Speech to text with word timings, for subtitles."""
import json
import os

import params as P
import subtitles as S
from registry import ToolError, tool

MODELS = ("tiny", "base", "small", "medium", "large-v3")


def _load(size):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise ToolError("the speech model is not installed in this job")
    threads = min(4, os.cpu_count() or 2)
    return WhisperModel(size, device="cpu", compute_type="int8", cpu_threads=threads, download_root=os.path.expanduser("~/.cache/nora-media/whisper"))


def transcribe_words(path, params):
    size = str(params.get("model") or "small").strip().lower()
    if size not in MODELS:
        size = "small"
    lang = str(params.get("language") or "").strip().lower()
    if lang in ("", "auto", "detect"):
        lang = None
    model = _load(size)
    segments, info = model.transcribe(
        str(path),
        language=lang,
        beam_size=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400},
        word_timestamps=True,
        condition_on_previous_text=False,
    )
    words = []
    full = []
    for seg in segments:
        full.append(seg.text.strip())
        for w in (seg.words or []):
            piece = (w.word or "").strip()
            if not piece:
                continue
            words.append({"word": piece, "start": round(float(w.start), 3), "end": round(float(w.end), 3)})
    meta = {"model": size, "language": getattr(info, "language", None),
            "language_probability": round(float(getattr(info, "language_probability", 0) or 0), 3),
            "duration": round(float(getattr(info, "duration", 0) or 0), 2),
            "words": len(words), "text_chars": sum(len(x) for x in full)}
    return words, meta


@tool("audio_transcribe")
def audio_transcribe(p, inputs, outdir):
    if len(inputs) != 1:
        raise ToolError("audio_transcribe takes exactly one file")
    src = inputs[0]["path"]
    size = P.choice(p, "model", list(MODELS), "small")
    words, meta = transcribe_words(src, {"model": size, "language": p.get("language") or ""})
    if not words:
        raise ToolError("no speech came out of that file; it may be music or silence")
    cues = S.cues_from_words(words,
                             max_chars=int(P.num(p, "max_chars", default=32, lo=12, hi=60, integer=True)),
                             max_dur=P.num(p, "max_cue_seconds", default=3.5, lo=1.0, hi=8.0),
                             max_gap=P.num(p, "max_gap_seconds", default=0.6, lo=0.2, hi=2.0))
    srt_path = outdir / "transcript.srt"
    srt_path.write_text(S.srt_from_cues(cues), encoding="utf-8")
    json_path = outdir / "transcript.json"
    json_path.write_text(json.dumps({"meta": meta, "cues": cues, "words": words}, ensure_ascii=False, indent=1), encoding="utf-8")
    txt_path = outdir / "transcript.txt"
    txt_path.write_text("\n".join(c["text"] for c in cues), encoding="utf-8")
    meta = dict(meta, cues=len(cues))
    return {"outputs": [
                {"path": srt_path, "name": "transcript.srt", "mime": "application/x-subrip"},
                {"path": json_path, "name": "transcript.json", "mime": "application/json"},
                {"path": txt_path, "name": "transcript.txt", "mime": "text/plain"},
            ],
            "meta": meta}
