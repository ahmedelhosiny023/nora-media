"""Video and audio tools, all ffmpeg, all on the runner.

Every command is built from validated parameters only - nothing from the
model reaches a shell. subprocess is always called with a list, never a
string, so there is no shell to inject into.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import params as P
import subtitles as S
from registry import ToolError, tool

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"

VIDEO_EXT = {"mp4": ("mp4", "video/mp4"), "webm": ("webm", "video/webm"), "mov": ("mov", "video/quicktime"),
             "mkv": ("mkv", "video/x-matroska"), "gif": ("gif", "image/gif")}
AUDIO_EXT = {"mp3": ("mp3", "audio/mpeg"), "m4a": ("m4a", "audio/mp4"), "aac": ("aac", "audio/aac"),
             "wav": ("wav", "audio/wav"), "opus": ("opus", "audio/ogg")}


def _run(args, timeout=1500):
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y"] + [str(a) for a in args]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ToolError("ffmpeg ran past the time limit for this job")
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()[-4:]
        raise ToolError("ffmpeg failed: " + " | ".join(tail)[:400])
    return r


def probe(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise ToolError("could not read that media file; it may be corrupt or not a video")
    j = json.loads(r.stdout or "{}")
    streams = j.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    try:
        duration = float((j.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    fps = 30.0
    if v and v.get("avg_frame_rate") and "/" in str(v["avg_frame_rate"]):
        num, den = str(v["avg_frame_rate"]).split("/")[:2]
        try:
            if float(den) > 0:
                fps = float(num) / float(den)
        except ValueError:
            pass
    return {
        "duration": duration,
        "width": int((v or {}).get("width") or 0),
        "height": int((v or {}).get("height") or 0),
        "fps": round(fps, 3) if fps and fps < 240 else 30.0,
        "has_video": v is not None,
        "has_audio": a is not None,
        "vcodec": (v or {}).get("codec_name"),
        "acodec": (a or {}).get("codec_name"),
        "bytes": int(os.path.getsize(path)),
    }


def _ff_path(path):
    """Escape a path for use inside an ffmpeg filter argument."""
    s = str(path)
    for ch in ("\\", ":", "'", ",", "[", "]"):
        s = s.replace(ch, "\\" + ch)
    return s


def _even(n):
    n = int(round(n))
    return n if n % 2 == 0 else n + 1


def _one_video(inputs, what="video"):
    if len(inputs) != 1:
        raise ToolError("%s takes exactly one input file, got %d" % (what, len(inputs)))
    src = inputs[0]["path"]
    info = probe(src)
    if not info["has_video"]:
        raise ToolError("that file has no video track")
    return src, info


@tool("video_cut")
def video_cut(p, inputs, outdir):
    src, info = _one_video(inputs, "video_cut")
    start = P.num(p, "start", default=0.0, lo=0.0)
    if p.get("end") not in (None, ""):
        end = P.num(p, "end", lo=0.0)
        dur = end - start
    else:
        dur = P.num(p, "duration", lo=0.1)
    if dur <= 0:
        raise ToolError("the end time must be after the start time")
    if info["duration"] and start >= info["duration"]:
        raise ToolError("the start time is past the end of the video (%.1fs)" % info["duration"])
    out = outdir / "cut.mp4"
    _run(["-ss", "%.3f" % start, "-i", src, "-t", "%.3f" % dur,
          "-map", "0:v:0", "-map", "0:a:0?",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out])
    return {"outputs": [{"path": out, "name": "cut.mp4", "mime": "video/mp4"}],
            "meta": {"start": start, "duration": round(dur, 3), "source_duration": info["duration"]}}


@tool("video_join")
def video_join(p, inputs, outdir):
    if len(inputs) < 2:
        raise ToolError("video_join needs at least two files")
    if len(inputs) > 8:
        raise ToolError("video_join takes at most 8 files")
    mode = P.choice(p, "mode", ["safe", "fast"], "safe")
    infos = [probe(i["path"]) for i in inputs]
    for i, info in zip(inputs, infos):
        if not info["has_video"]:
            raise ToolError("%s has no video track" % i["name"])
    out = outdir / "joined.mp4"

    same = len({(x["width"], x["height"], round(x["fps"]), x["vcodec"], x["acodec"]) for x in infos}) == 1
    if mode == "fast" and same:
        lst = outdir / "list.txt"
        with open(lst, "w", encoding="utf-8") as f:
            for i in inputs:
                f.write("file '%s'\n" % str(Path(i["path"]).resolve()).replace("'", "'\\''"))
        _run(["-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-movflags", "+faststart", out])
        return {"outputs": [{"path": out, "name": "joined.mp4", "mime": "video/mp4"}],
                "meta": {"mode": "fast", "clips": len(inputs)}}

    w, h = _even(infos[0]["width"]), _even(infos[0]["height"])
    fps = infos[0]["fps"] if 1 <= infos[0]["fps"] <= 120 else 30
    parts, pairs = [], []
    for idx, (inp, info) in enumerate(zip(inputs, infos)):
        parts.append("[%d:v]scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2,"
                     "setsar=1,fps=%s,format=yuv420p[v%d]" % (idx, w, h, w, h, fps, idx))
        if info["has_audio"]:
            parts.append("[%d:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a%d]" % (idx, idx))
        else:
            parts.append("anullsrc=r=48000:cl=stereo,atrim=0:%.3f,aformat=sample_fmts=fltp:channel_layouts=stereo[a%d]"
                         % (max(0.1, info["duration"]), idx))
        pairs.append("[v%d][a%d]" % (idx, idx))
    fc = ";".join(parts) + ";" + "".join(pairs) + "concat=n=%d:v=1:a=1[vo][ao]" % len(inputs)
    ins_args = []
    for i in inputs:
        ins_args += ["-i", str(i["path"])]
    _run(ins_args + ["-filter_complex", fc, "-map", "[vo]", "-map", "[ao]",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
          "-movflags", "+faststart", out])
    return {"outputs": [{"path": out, "name": "joined.mp4", "mime": "video/mp4"}],
            "meta": {"mode": "safe", "clips": len(inputs), "width": w, "height": h, "fps": fps}}


@tool("video_compress")
def video_compress(p, inputs, outdir):
    src, info = _one_video(inputs, "video_compress")
    crf = P.opt_num(p, "crf", lo=16, hi=40, integer=True)
    target_mb = P.opt_num(p, "target_mb", lo=0.2, hi=19.5)
    max_width = P.opt_num(p, "max_width", lo=120, hi=4096, integer=True)
    if crf is None and target_mb is None:
        crf = 28
    out = outdir / "compressed.mp4"
    args = ["-i", src, "-map", "0:v:0", "-map", "0:a:0?"]
    if max_width and info["width"] > max_width:
        args += ["-vf", "scale=%d:-2:flags=lanczos" % _even(max_width)]
    if target_mb is not None:
        if not info["duration"]:
            raise ToolError("cannot target a size for a file with no readable duration")
        total_kbps = (target_mb * 8 * 1024) / info["duration"]
        audio_kbps = 96
        video_kbps = max(180, int(total_kbps - audio_kbps))
        args += ["-c:v", "libx264", "-preset", "medium", "-b:v", "%dk" % video_kbps,
                 "-maxrate", "%dk" % int(video_kbps * 1.4), "-bufsize", "%dk" % int(video_kbps * 2)]
    else:
        args += ["-c:v", "libx264", "-preset", "medium", "-crf", str(int(crf))]
    args += ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out]
    _run(args)
    after = os.path.getsize(out)
    return {"outputs": [{"path": out, "name": "compressed.mp4", "mime": "video/mp4"}],
            "meta": {"before_bytes": info["bytes"], "after_bytes": after,
                     "saved_percent": round(100 - (after * 100.0 / info["bytes"]), 1) if info["bytes"] else None,
                     "mode": "target_size" if target_mb is not None else "quality", "crf": crf}}


@tool("video_convert")
def video_convert(p, inputs, outdir):
    src, info = _one_video(inputs, "video_convert")
    fmt = P.choice(p, "format", list(VIDEO_EXT.keys()), "mp4")
    ext, mime = VIDEO_EXT[fmt]
    out = outdir / ("converted." + ext)
    if fmt == "gif":
        width = int(P.num(p, "max_width", default=480, lo=120, hi=1080, integer=True))
        fps = int(P.num(p, "fps", default=12, lo=5, hi=30, integer=True))
        _run(["-i", src, "-vf",
              "fps=%d,scale=%d:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer"
              % (fps, _even(width)), "-loop", "0", out])
    elif fmt == "webm":
        _run(["-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libvpx-vp9", "-crf", "34", "-b:v", "0",
              "-row-mt", "1", "-c:a", "libopus", "-b:a", "96k", out])
    elif fmt == "mov":
        _run(["-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
              "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", out])
    elif fmt == "mkv":
        _run(["-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
              "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", out])
    else:
        _run(["-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
              "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
              "-movflags", "+faststart", out])
    return {"outputs": [{"path": out, "name": out.name, "mime": mime}],
            "meta": {"format": fmt, "bytes": os.path.getsize(out)}}


@tool("video_extract_audio")
def video_extract_audio(p, inputs, outdir):
    if len(inputs) != 1:
        raise ToolError("video_extract_audio takes exactly one input file")
    src = inputs[0]["path"]
    info = probe(src)
    if not info["has_audio"]:
        raise ToolError("that file has no audio track")
    fmt = P.choice(p, "format", list(AUDIO_EXT.keys()), "mp3")
    ext, mime = AUDIO_EXT[fmt]
    kbps = int(P.num(p, "bitrate_kbps", default=160, lo=32, hi=320, integer=True))
    out = outdir / ("audio." + ext)
    if fmt == "wav":
        _run(["-i", src, "-vn", "-c:a", "pcm_s16le", "-ar", "44100", out])
    elif fmt == "m4a":
        _run(["-i", src, "-vn", "-c:a", "aac", "-b:a", "%dk" % kbps, out])
    elif fmt == "aac":
        _run(["-i", src, "-vn", "-c:a", "aac", "-b:a", "%dk" % kbps, out])
    elif fmt == "opus":
        _run(["-i", src, "-vn", "-c:a", "libopus", "-b:a", "%dk" % kbps, out])
    else:
        _run(["-i", src, "-vn", "-c:a", "libmp3lame", "-b:a", "%dk" % kbps, out])
    return {"outputs": [{"path": out, "name": "audio." + ext, "mime": mime}],
            "meta": {"format": fmt, "bytes": os.path.getsize(out), "duration": info["duration"]}}


@tool("video_burn_subtitles")
def video_burn_subtitles(p, inputs, outdir):
    src, info = _one_video(inputs, "video_burn_subtitles")
    srt = (p.get("srt") or "").strip()
    want_transcribe = P.flag(p, "transcribe", not bool(srt))
    asr_meta = None
    if not srt:
        if not want_transcribe:
            raise ToolError("give me the subtitle text or set transcribe")
        import asr_ops

        words, asr_meta = asr_ops.transcribe_words(src, {
            "model": p.get("asr_model") or "small",
            "language": p.get("language") or "ar",
        })
        cues = S.cues_from_words(words,
                                 max_chars=int(P.num(p, "max_chars", default=32, lo=12, hi=60, integer=True)),
                                 max_dur=P.num(p, "max_cue_seconds", default=3.5, lo=1.0, hi=8.0),
                                 max_gap=P.num(p, "max_gap_seconds", default=0.6, lo=0.2, hi=2.0))
    else:
        cues = S.cues_from_srt(srt)
    if not cues:
        raise ToolError("no subtitle lines came out of that; check the audio or the subtitle text")

    font = P.text(p, "font", "Noto Kufi Arabic", 60)
    font_size = P.opt_num(p, "font_size", lo=14, hi=200, integer=True)
    margin_v = P.opt_num(p, "margin_v", lo=0, hi=2000, integer=True)
    ass = S.ass_from_cues(cues, info["width"], info["height"], font=font, font_size=font_size,
                          primary=P.text(p, "colour", "&H00FFFFFF", 20),
                          outline_colour=P.text(p, "outline_colour", "&H00000000", 20),
                          margin_v=margin_v, bold=P.flag(p, "bold", True),
                          alignment=int(P.num(p, "alignment", default=2, lo=1, hi=9, integer=True)))
    ass_path = outdir / "subs.ass"
    ass_path.write_text(ass, encoding="utf-8")
    srt_path = outdir / "subs.srt"
    srt_path.write_text(S.srt_from_cues(cues), encoding="utf-8")

    vf = "ass=%s" % _ff_path(ass_path)
    if FONTS_DIR.is_dir():
        vf += ":fontsdir=%s" % _ff_path(FONTS_DIR)
    out = outdir / "subtitled.mp4"
    _run(["-i", src, "-vf", vf, "-map", "0:v:0", "-map", "0:a:0?",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
          "-c:a", "copy", "-movflags", "+faststart", out], timeout=1700)
    return {"outputs": [
                {"path": out, "name": "subtitled.mp4", "mime": "video/mp4"},
                {"path": srt_path, "name": "subtitles.srt", "mime": "application/x-subrip"},
            ],
            "meta": {"cues": len(cues), "font": font, "font_size": font_size or "auto",
                     "transcribed": asr_meta is not None, "asr": asr_meta}}
