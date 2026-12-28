"""Cue building, SRT and ASS output.

Arabic is written right-to-left and needs shaping; libass does the shaping and
the bidi reordering itself, so the text goes in as plain logical-order UTF-8
and the ASS style only has to be right (font, size, position, alignment).
"""

PUNCT_END = ("،", ".", "!", "?", "؟", ":", "؛", "…", "”", '"')


def _srt_time(t):
    if t < 0:
        t = 0
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def _ass_time(t):
    if t < 0:
        t = 0
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return "%d:%02d:%02d.%02d" % (h, m, s, cs)


def cues_from_words(words, max_chars=32, max_dur=3.5, max_gap=0.6):
    """Group word timings into one-line cues that fit a phone screen."""
    cues = []
    cur = []
    for w in words:
        piece = str(w.get("word", "")).strip()
        if not piece:
            continue
        start = float(w.get("start") or 0.0)
        end = float(w.get("end") or start + 0.2)
        if cur:
            joined_len = sum(len(x["text"]) + 1 for x in cur) + len(piece)
            gap = start - cur[-1]["end"]
            too_long = joined_len > max_chars
            too_slow = (end - cur[0]["start"]) > max_dur
            if too_long or too_slow or gap > max_gap:
                cues.append(_close(cur))
                cur = []
        cur.append({"text": piece, "start": start, "end": end})
        if piece.endswith(PUNCT_END) and len(cur) >= 2:
            cues.append(_close(cur))
            cur = []
    if cur:
        cues.append(_close(cur))
    for i, c in enumerate(cues):
        nxt = cues[i + 1]["start"] if i + 1 < len(cues) else None
        if c["end"] - c["start"] < 0.8:
            c["end"] = c["start"] + 0.8
        if nxt is not None and c["end"] > nxt - 0.02:
            c["end"] = max(c["start"] + 0.3, nxt - 0.02)
    return cues


def _close(bucket):
    return {
        "start": bucket[0]["start"],
        "end": bucket[-1]["end"] + 0.15,
        "text": " ".join(x["text"] for x in bucket),
    }


def cues_from_srt(text):
    """Parse an SRT the app or the model wrote."""
    import re

    cues = []
    blocks = re.split(r"\r?\n\r?\n+", (text or "").strip())
    for block in blocks:
        lines = [ln for ln in block.splitlines() if ln.strip() != ""]
        if not lines:
            continue
        idx = 0
        if re.match(r"^\d+$", lines[0].strip()):
            idx = 1
        if idx >= len(lines):
            continue
        m = re.match(
            r"^\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})",
            lines[idx].strip(),
        )
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        body = " ".join(x.strip() for x in lines[idx + 1:]).strip()
        if body:
            cues.append({"start": start, "end": max(end, start + 0.2), "text": body})
    return cues


def srt_from_cues(cues):
    out = []
    for i, c in enumerate(cues, 1):
        out.append("%d\n%s --> %s\n%s\n" % (i, _srt_time(c["start"]), _srt_time(c["end"]), c["text"]))
    return "\n".join(out)


def _ass_text(s):
    return str(s).replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def ass_from_cues(cues, width, height, font="Noto Kufi Arabic", font_size=None,
                  primary="&H00FFFFFF", outline_colour="&H00000000", back="&H64000000",
                  outline=None, shadow=1, margin_v=None, margin_h=None, bold=True,
                  alignment=2):
    vertical = height >= width
    if font_size is None:
        # 96px on a 1080x1920 short: one line of ~30 Arabic characters fills
        # the frame width and stays legible on a phone.
        font_size = max(24, int(round(height * (0.05 if vertical else 0.045))))
    if margin_v is None:
        margin_v = int(round(height * (0.15 if vertical else 0.06)))
    if margin_h is None:
        margin_h = int(round(width * 0.06))
    if outline is None:
        outline = max(2, int(round(font_size * 0.05)))
    head = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: %d\n"
        "PlayResY: %d\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "YCbCr Matrix: TV.709\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Nora,%s,%d,%s,%s,%s,%s,%d,0,0,0,100,100,0,0,1,%d,%d,%d,%d,%d,%d,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        % (width, height, font, font_size, primary, primary, outline_colour, back,
           -1 if bold else 0, outline, shadow, alignment, margin_h, margin_h, margin_v)
    )
    rows = []
    for c in cues:
        rows.append("Dialogue: 0,%s,%s,Nora,,0,0,0,,%s" % (_ass_time(c["start"]), _ass_time(c["end"]), _ass_text(c["text"])))
    return head + "\n".join(rows) + "\n"
