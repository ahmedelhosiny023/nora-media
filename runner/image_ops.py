"""Background removal (rembg, MIT code; u2net weights, Apache-2.0)."""
import os

import params as P
from registry import ToolError, tool

MODELS = ("u2net", "u2net_human_seg", "isnet-general-use")


def _hex_rgb(value):
    v = str(value).strip().lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if len(v) != 6:
        raise ToolError("background must be 'transparent', 'white' or a hex colour like #f5f1e8")
    try:
        return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        raise ToolError("background must be 'transparent', 'white' or a hex colour like #f5f1e8")


@tool("image_cutout")
def image_cutout(p, inputs, outdir):
    if len(inputs) != 1:
        raise ToolError("image_cutout takes exactly one image")
    try:
        from PIL import Image, ImageOps
        from rembg import new_session, remove
    except ImportError:
        raise ToolError("the background-removal model is not installed in this job")
    src = inputs[0]["path"]
    try:
        img = Image.open(src)
        img.load()
    except Exception:
        raise ToolError("that file is not an image I can open")
    img = ImageOps.exif_transpose(img).convert("RGBA")
    if img.width * img.height > 24_000_000:
        raise ToolError("that image is too large to cut out; keep it under 24 megapixels")

    model_name = P.choice(p, "model", list(MODELS), "u2net")
    alpha = P.flag(p, "alpha_matting", False)
    try:
        session = new_session(model_name)
        out_img = remove(img, session=session)
    except Exception as e:  # noqa: BLE001
        raise ToolError("background removal failed: %s" % str(e)[:200])

    bg = P.text(p, "background", "transparent", 20).strip().lower()
    if bg not in ("transparent", "none", ""):
        rgb = (255, 255, 255) if bg == "white" else _hex_rgb(bg)
        plate = Image.new("RGBA", out_img.size, rgb + (255,))
        plate.alpha_composite(out_img)
        out_img = plate.convert("RGB")
        out = outdir / "cutout.jpg"
        out_img.save(out, "JPEG", quality=92, optimize=True)
        mime = "image/jpeg"
    else:
        out = outdir / "cutout.png"
        out_img.save(out, "PNG", optimize=True)
        mime = "image/png"
    return {"outputs": [{"path": out, "name": out.name, "mime": mime}],
            "meta": {"model": model_name, "background": bg or "transparent",
                     "width": out_img.width, "height": out_img.height, "bytes": os.path.getsize(out)}}
