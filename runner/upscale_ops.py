"""Upscaling with Real-ESRGAN weights (BSD-3-Clause), run through spandrel (MIT)."""
import os
import urllib.request
from pathlib import Path

import params as P
from registry import ToolError, tool

WEIGHTS = {
    "photo": ("RealESRGAN_x4plus.pth",
              "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth"),
    "anime": ("RealESRGAN_x4plus_anime_6B.pth",
              "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth"),
}
CACHE = Path(os.path.expanduser("~/.cache/nora-media/weights"))


def _weights(kind):
    name, url = WEIGHTS[kind]
    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / name
    if not dest.exists() or dest.stat().st_size < 10_000_000:
        tmp = dest.with_suffix(".part")
        try:
            urllib.request.urlretrieve(url, tmp)
        except Exception as e:  # noqa: BLE001
            raise ToolError("could not download the upscaling model: %s" % str(e)[:150])
        tmp.replace(dest)
    return dest


def _load_model(kind):
    try:
        import torch
        from spandrel import ModelLoader
    except ImportError:
        raise ToolError("the upscaling model is not installed in this job")
    torch.set_grad_enabled(False)
    torch.set_num_threads(min(4, os.cpu_count() or 2))
    desc = ModelLoader().load_from_file(str(_weights(kind)))
    model = desc.model.eval()
    return model, int(desc.scale)


def _tiled(model, x, scale, tile=256, overlap=16):
    import torch

    _, _, h, w = x.shape
    out = torch.zeros((1, 3, h * scale, w * scale), dtype=x.dtype)
    for y in range(0, h, tile):
        for xx in range(0, w, tile):
            py0, px0 = max(0, y - overlap), max(0, xx - overlap)
            py1, px1 = min(h, y + tile + overlap), min(w, xx + tile + overlap)
            with torch.no_grad():
                o = model(x[:, :, py0:py1, px0:px1])
            oy0, ox0 = y * scale, xx * scale
            oy1, ox1 = min(h, y + tile) * scale, min(w, xx + tile) * scale
            sy, sx = (y - py0) * scale, (xx - px0) * scale
            out[:, :, oy0:oy1, ox0:ox1] = o[:, :, sy:sy + (oy1 - oy0), sx:sx + (ox1 - ox0)]
    return out


@tool("image_upscale")
def image_upscale(p, inputs, outdir):
    if len(inputs) != 1:
        raise ToolError("image_upscale takes exactly one image")
    try:
        import numpy as np
        import torch
        from PIL import Image, ImageOps
    except ImportError:
        raise ToolError("the upscaling model is not installed in this job")
    src = inputs[0]["path"]
    try:
        img = Image.open(src)
        img.load()
    except Exception:
        raise ToolError("that file is not an image I can open")
    img = ImageOps.exif_transpose(img).convert("RGB")
    if img.width * img.height > 4_000_000:
        raise ToolError("that image is too large to upscale; keep it under 4 megapixels")

    want = int(P.num(p, "scale", default=2, lo=2, hi=4, integer=True))
    want = 2 if want < 4 else 4
    kind = P.choice(p, "model", list(WEIGHTS.keys()), "photo")
    max_side = int(P.num(p, "max_output_side", default=4096, lo=512, hi=8192, integer=True))

    model, native = _load_model(kind)

    # Shrink the source first when the answer would overshoot the cap, and again when the
    # inference itself would need more memory than a runner has. Both happen before the
    # model sees the picture, because the output tensor is allocated whole.
    if max(img.size) * want > max_side:
        ratio = max_side / float(max(img.size) * want)
        img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)
    if img.width * img.height * native * native > 16_000_000:
        ratio = (16_000_000 / float(img.width * img.height * native * native)) ** 0.5
        img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)

    x = torch.from_numpy(np.asarray(img, dtype=np.float32) / 255.0).permute(2, 0, 1).unsqueeze(0)
    out = _tiled(model, x, native)
    res = out.clamp(0, 1).squeeze(0).permute(1, 2, 0).numpy()
    result = Image.fromarray((res * 255.0 + 0.5).astype(np.uint8))

    target_factor = native if want >= native else want
    if native > target_factor:
        result = result.resize((img.width * target_factor, img.height * target_factor), Image.LANCZOS)
    if max(result.size) > max_side:
        ratio = max_side / float(max(result.size))
        result = result.resize((max(1, int(result.width * ratio)), max(1, int(result.height * ratio))), Image.LANCZOS)
    out_path = outdir / "upscaled.jpg"
    result.save(out_path, "JPEG", quality=94, optimize=True, subsampling=0)
    return {"outputs": [{"path": out_path, "name": "upscaled.jpg", "mime": "image/jpeg"}],
            "meta": {"model": kind, "engine_scale": native, "requested_scale": want,
                     "width": result.width, "height": result.height,
                     "source_width": img.width, "source_height": img.height,
                     "bytes": os.path.getsize(out_path)}}
