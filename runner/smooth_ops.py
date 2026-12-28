"""Smoothing a clip: raising its frame rate, slowing it down, or cutting the dead air."""
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import params as P
import video_ops as V
from registry import ToolError, tool

RIFE_CACHE = Path(os.path.expanduser("~/.cache/nora-media/rife"))
MODELS = {"smooth": "rife-v4.6", "anime": "rife-anime", "hd": "rife-HD"}


def _rife_binary():
    found = sorted(RIFE_CACHE.glob("rife-ncnn-vulkan-*/rife-ncnn-vulkan"))
    if not found:
        raise ToolError("the frame interpolation model is not installed in this job")
    binary = found[-1]
    try:
        binary.chmod(0o755)
    except Exception:
        pass
    return binary


@tool("rife_interpolate")
def rife_interpolate(p, inputs, outdir):
    """More frames per second, or the same frames spread over a longer time."""
    src, info = V._one_video(inputs, "rife_interpolate")
    if not info["fps"] or info["fps"] < 1:
        raise ToolError("could not read the frame rate of that video")

    fps = P.opt_num(p, "fps", lo=1, hi=240)
    speed = P.opt_num(p, "speed", lo=0.1, hi=4.0)
    if fps is not None:
        factor = float(fps) / info["fps"]
    elif speed is not None:
        factor = 1.0 / float(speed)
    else:
        factor = 2.0
    if factor <= 1.001:
        raise ToolError("that would not add any frames; ask for a higher frame rate or a slower speed")
    if factor > 8:
        raise ToolError("that is more than eight times the frames; the free runner cannot do that")

    model = MODELS[P.choice(p, "model", list(MODELS.keys()), "smooth")]
    in_frames = max(1, int(round(info["duration"] * info["fps"])))
    out_frames = int(round(in_frames * factor))
    if out_frames > 3600:
        raise ToolError("that clip needs %d frames, over the 3600 the free runner can do in one job; "
                        "cut it shorter first" % out_frames)

    work = outdir / "rife"
    frames_in = work / "in"
    frames_out = work / "out"
    frames_in.mkdir(parents=True, exist_ok=True)
    frames_out.mkdir(parents=True, exist_ok=True)
    V._run(["-i", src, "-vsync", "0", str(frames_in / "%08d.png")])
    have = len(list(frames_in.glob("*.png")))
    if not have:
        raise ToolError("could not read any frames out of that video")

    binary = _rife_binary()
    threads = max(1, min(4, os.cpu_count() or 2))
    cmd = [str(binary), "-i", str(frames_in), "-o", str(frames_out), "-n", str(out_frames),
           "-m", model, "-g", "-1", "-j", "%d:2:2" % threads]
    t0 = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1700, cwd=str(binary.parent))
    except subprocess.TimeoutExpired:
        raise ToolError("the interpolation ran past the time limit for this job; cut the clip shorter")
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
        raise ToolError("the interpolation failed: " + " | ".join(tail)[:300])
    produced = len(list(frames_out.glob("*.png")))
    if produced < 2:
        raise ToolError("the interpolation produced no frames")
    seconds = time.time() - t0

    if fps is not None:
        out_fps = float(fps)
        keep_audio = True
        tempo = None
    else:
        out_fps = info["fps"]
        keep_audio = 0.5 <= factor <= 2.0
        tempo = 1.0 / factor
    out = outdir / "smoothed.mp4"
    args = ["-framerate", "%.6f" % out_fps, "-i", str(frames_out / "%08d.png")]
    if keep_audio and info["has_audio"]:
        args += ["-i", src, "-map", "0:v:0", "-map", "1:a:0?"]
        if tempo:
            args += ["-filter:a", "atempo=%.4f" % tempo]
        args += ["-c:a", "aac", "-b:a", "160k"]
    else:
        args += ["-map", "0:v:0"]
    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", str(out)]
    V._run(args, timeout=1700)
    shutil.rmtree(work, ignore_errors=True)
    return {"outputs": [{"path": out, "name": "smoothed.mp4", "mime": "video/mp4"}],
            "meta": {"source_fps": info["fps"], "output_fps": round(out_fps, 3),
                     "factor": round(factor, 3), "model": model,
                     "frames_in": have, "frames_out": produced,
                     "seconds": round(seconds, 1),
                     "audio": "kept" if (keep_audio and info["has_audio"]) else "dropped",
                     "bytes": os.path.getsize(out)}}


def _silences(src, threshold_db, min_silence):
    r = subprocess.run([V.FFMPEG, "-hide_banner", "-nostdin", "-i", str(src),
                        "-af", "silencedetect=noise=%ddB:d=%.3f" % (int(threshold_db), min_silence),
                        "-f", "null", "-"],
                       capture_output=True, text=True, timeout=900)
    text = (r.stderr or "") + (r.stdout or "")
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", text)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", text)]
    return list(zip(starts, ends))


def _cut_with_ffmpeg(src, out, info, threshold_db, min_silence, padding):
    silences = _silences(src, threshold_db, min_silence)
    if not silences:
        raise ToolError("no silence long enough was found in that clip")
    total = info["duration"]
    keep = []
    cursor = 0.0
    for start, end in silences:
        keep_end = max(cursor, start + padding)
        if keep_end - cursor > 0.15:
            keep.append((cursor, keep_end))
        cursor = max(cursor, end - padding)
    if total - cursor > 0.15:
        keep.append((cursor, total))
    if not keep:
        raise ToolError("that clip is all silence")

    filters = []
    for index in range(len(keep)):
        filters.append("[%d:v]setpts=PTS-STARTPTS[v%d];[%d:a]asetpts=PTS-STARTPTS[a%d]" % (index, index, index, index))
    graph = ";".join(filters) + ";"
    graph += "".join("[v%d][a%d]" % (i, i) for i in range(len(keep)))
    graph += "concat=n=%d:v=1:a=1[vo][ao]" % len(keep)
    cmd = [V.FFMPEG, "-hide_banner", "-nostdin", "-y"]
    for a, b in keep:
        cmd += ["-ss", "%.3f" % a, "-to", "%.3f" % b, "-i", str(src)]
    cmd += ["-filter_complex", graph, "-map", "[vo]", "-map", "[ao]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1700)
    except subprocess.TimeoutExpired:
        raise ToolError("cutting the silence ran past the time limit for this job")
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()[-3:]
        raise ToolError("could not cut the silence: " + " | ".join(tail)[:300])
    return len(keep)


@tool("auto_editor")
def auto_editor(p, inputs, outdir):
    """Cut the silence and the dead air out of a clip."""
    src, info = V._one_video(inputs, "auto_editor")
    if not info["has_audio"]:
        raise ToolError("that clip has no sound, so there is no silence to find")
    threshold_db = P.num(p, "silence_db", default=-30, lo=-60, hi=-10)
    min_silence = P.num(p, "min_silence", default=0.5, lo=0.1, hi=5.0)
    padding = P.num(p, "padding", default=0.1, lo=0.0, hi=1.0)
    engine = P.choice(p, "engine", ["auto", "auto-editor", "ffmpeg"], "auto")
    out = outdir / "trimmed.mp4"

    if engine in ("auto", "auto-editor") and shutil.which("auto-editor"):
        cmd = ["auto-editor", str(src), "--edit", "audio:threshold=%ddB" % int(threshold_db),
               "--margin", "%.2fsec,%.2fsec" % (padding, padding), "-o", str(out)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=1700)
            if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
                after = V.probe(out)
                return {"outputs": [{"path": out, "name": "trimmed.mp4", "mime": "video/mp4"}],
                        "meta": {"engine": "auto-editor", "silence_db": threshold_db,
                                 "padding": padding, "before_seconds": round(info["duration"], 2),
                                 "after_seconds": round(after["duration"], 2),
                                 "bytes": os.path.getsize(out)}}
            if engine == "auto-editor":
                tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
                raise ToolError("auto-editor failed: " + " | ".join(tail)[:300])
        except FileNotFoundError:
            if engine == "auto-editor":
                raise ToolError("auto-editor is not installed in this job")

    pieces = _cut_with_ffmpeg(src, out, info, threshold_db, min_silence, padding)
    after = V.probe(out)
    return {"outputs": [{"path": out, "name": "trimmed.mp4", "mime": "video/mp4"}],
            "meta": {"engine": "ffmpeg", "silence_db": threshold_db, "padding": padding,
                     "min_silence": min_silence, "pieces_kept": pieces,
                     "before_seconds": round(info["duration"], 2),
                     "after_seconds": round(after["duration"], 2),
                     "bytes": os.path.getsize(out)}}
