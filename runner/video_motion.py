"""Motion graphics: HTML and code rendered to a real video file.

HyperFrames (Apache-2.0) is the renderer. It drives a headless Chrome through a
composition's timeline frame by frame and encodes the frames with ffmpeg, so
what comes back is a normal MP4 that plays anywhere.

The tool takes either a whole composition project (a zip with index.html and its
assets) or a single HTML document, renders it, and mixes in a music or effects
track when one is supplied. It does not make music: an audio file has to arrive
with the job, from a source whose licence allows commercial use.
"""
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

import params as P
from registry import ToolError, tool

HYPERFRAMES_VERSION = "0.10.80"
# The CLI refuses to run on an older Node, and the runner image ships Node 20, so
# the pinned 22 comes from the cache the install step fills.
NODE_DIR = Path.home() / ".cache" / "nora-media" / "node22"
CLI = Path.home() / ".cache" / "nora-media" / "hyperframes" / "node_modules" / ".bin" / "hyperframes"
RENDER_TIMEOUT = 15 * 60
MAX_PROJECT_BYTES = 96 * 1024 * 1024

DEFAULT_HTML = """<!doctype html>
<html lang="en" data-resolution="portrait">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=1080, height=1920" />
    <style>
      html, body { margin: 0; width: 1080px; height: 1920px; overflow: hidden; background: #0b1020; }
      #root { display: flex; align-items: center; justify-content: center; height: 100%;
              color: #fff; font-family: sans-serif; font-size: 96px; }
    </style>
  </head>
  <body>
    <div id="root" data-composition-id="main" data-start="0" data-duration="%(duration)s"
         data-width="1080" data-height="1920">%(text)s</div>
    <script>
      window.__timelines = window.__timelines || {};
      window.__timelines["main"] = { seek() {}, duration() { return %(duration)s; } };
    </script>
  </body>
</html>
"""


def _node_env():
    env = dict(os.environ)
    if NODE_DIR.exists():
        env["PATH"] = str(NODE_DIR / "bin") + os.pathsep + env.get("PATH", "")
    return env


def _run(cmd, cwd=None, env=None, timeout=RENDER_TIMEOUT):
    try:
        return subprocess.run(cmd, cwd=cwd, env=env or _node_env(), capture_output=True,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ToolError("the render ran past %d minutes and was stopped" % (timeout // 60))
    except OSError as e:
        raise ToolError("could not start the renderer: %s" % str(e)[:200])


def _check_cli():
    if not CLI.exists():
        raise ToolError("the motion renderer is not installed in this job")
    return [str(CLI)]


def _unzip_project(src, dest):
    if src.stat().st_size > MAX_PROJECT_BYTES:
        raise ToolError("that project is larger than %d MB" % (MAX_PROJECT_BYTES // (1024 * 1024)))
    if not zipfile.is_zipfile(src):
        raise ToolError("that file is not a zip; send the composition folder as a zip")
    with zipfile.ZipFile(src) as z:
        for name in z.namelist():
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise ToolError("that zip contains a path that points outside the project")
        z.extractall(dest)
    # A zip of a folder arrives with the folder at the top; step into it.
    entries = [p for p in dest.iterdir() if p.name not in ("__MACOSX",)]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest


def _write_project(dest, html, duration):
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "index.html").write_text(html, "utf-8")
    (dest / "hyperframes.json").write_text(json.dumps({"name": "clip"}), "utf-8")
    (dest / "package.json").write_text(json.dumps({"name": "clip", "private": True}), "utf-8")
    return dest


def _probe(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json",
                            "-show_format", "-show_streams", str(path)],
                           capture_output=True, text=True, timeout=120)
        data = json.loads(r.stdout or "{}")
    except Exception:  # noqa: BLE001
        return {}
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    return {
        "seconds": round(float(data.get("format", {}).get("duration") or 0), 2),
        "bytes": int(data.get("format", {}).get("size") or 0),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "codec": video.get("codec_name") or "",
        "has_audio": bool(audio),
    }


def _mix_audio(video, audio, out, volume=1.0, fade_out=0.0, start=0.0):
    """Put a supplied track under the clip: trimmed, faded, and no longer than it."""
    filters = ["volume=%s" % volume]
    if start:
        filters.insert(0, "atrim=start=%s" % start)
    if fade_out:
        filters.append("afade=t=out:st=%s:d=%s" % (max(0.0, (fade_out)), 1.0))
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(video), "-i", str(audio),
           "-filter_complex", "[1:a]%s[a]" % ",".join(filters),
           "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
           "-shortest", str(out)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        raise ToolError("mixing the audio ran past ten minutes and was stopped")
    if r.returncode != 0 or not out.exists():
        raise ToolError("could not mix the audio in: %s" % ((r.stderr or "").strip()[:200]))


@tool("video_motion")
def video_motion(p, inputs, outdir):
    """Render an HTML composition to MP4, with an optional music or effects track."""
    fps = int(P.num(p, "fps", default=30, lo=1, hi=60, integer=True))
    quality = P.choice(p, "quality", ["draft", "looks", "delivery"], "looks")
    duration = float(P.num(p, "duration", default=0, lo=0, hi=120))
    volume = P.num(p, "audio_volume", default=1.0, lo=0, hi=4)
    audio_start = P.num(p, "audio_start", default=0.0, lo=0, hi=600)
    fade_out = P.flag(p, "audio_fade_out", True)
    html = p.get("html")
    name = re.sub(r"[^A-Za-z0-9._-]", "_", P.text(p, "filename", "clip.mp4", 80)) or "clip.mp4"
    if not name.lower().endswith(".mp4"):
        name += ".mp4"

    if len(inputs) > 2:
        raise ToolError("video_motion takes the project and at most one audio file")
    project_zip = None
    audio = None
    for item in inputs:
        path = Path(item["path"])
        mime = (item.get("mime") or "").lower()
        if path.suffix.lower() in (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac") or mime.startswith("audio/"):
            audio = path
        else:
            project_zip = path
    if not project_zip and not html:
        raise ToolError("send the composition as a zip, or an html document to render")

    outdir = Path(outdir).resolve()
    work = (outdir.parent / "motion-work").resolve()
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    if project_zip is not None:
        project = _unzip_project(project_zip, work / "project")
        if not (project / "index.html").exists():
            found = list(project.glob("**/index.html"))
            if not found:
                raise ToolError("that project has no index.html, so there is nothing to render")
            project = found[0].parent
    else:
        if duration <= 0:
            raise ToolError("an html document needs a duration in seconds")
        project = _write_project(work / "project", str(html), duration)

    cli = _check_cli()
    out = work / name
    cmd = cli + ["render", str(project), "-o", str(out), "--fps", str(fps),
                 "--quality", quality, "--format", "mp4", "--workers", "1", "--quiet"]
    started = time.time()
    r = _run(cmd, cwd=str(project))
    took = int(time.time() - started)
    log = (r.stdout or "") + "\n" + (r.stderr or "")
    if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        raise ToolError(_render_error(log))

    mixed = None
    if audio is not None:
        mixed = work / ("mixed-" + name)
        _mix_audio(out, audio, mixed, volume=volume, start=audio_start,
                   fade_out=1.0 if fade_out else 0.0)
        out = mixed

    probe = _probe(out)
    if probe.get("seconds", 0) < 0.5 or probe.get("width", 0) == 0:
        raise ToolError("the render finished but the file is not a playable video")
    final = outdir / name
    shutil.move(str(out), str(final))
    return {"outputs": [{"path": str(final), "name": final.name, "mime": "video/mp4"}],
            "meta": {"render_seconds": took, "fps": fps, "quality": quality,
                     "workers": 1, "bytes": probe.get("bytes"), "seconds": probe.get("seconds"),
                     "width": probe.get("width"), "height": probe.get("height"),
                     "codec": probe.get("codec"),
                     "audio": ({"file": audio.name, "volume": volume,
                                "start": audio_start, "fade_out": bool(fade_out)} if audio else None),
                     "renderer": "hyperframes %s" % HYPERFRAMES_VERSION}}


def _render_error(log):
    """What the renderer said, in the fewest words that still say what to fix."""
    lines = [l.strip() for l in (log or "").splitlines() if l.strip()]
    for line in lines:
        if line.startswith("@hf-error"):
            try:
                data = json.loads(line.split(" ", 1)[1])
                return str(data.get("message") or data.get("error") or line)[:400]
            except Exception:  # noqa: BLE001
                return line[:400]
    for line in lines:
        if re.search(r"error|failed|cannot|missing", line, re.I) and not line.startswith("@"):
            return line[:400]
    return "the render failed: %s" % (" ".join(lines[-3:])[:300] or "no output from the renderer")
