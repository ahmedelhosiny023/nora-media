"""Documents and PDF: make one, convert one, or turn pictures into one."""
import html as html_mod
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import params as P
from registry import ToolError, tool

ARABIC = re.compile(r"[\u0600-\u06FF]")
PAGE = {"a4": "A4", "letter": "Letter", "a5": "A5"}
SOFFICE = shutil.which("soffice") or shutil.which("libreoffice") or "soffice"


def _text_of(inputs, p):
    if inputs:
        src = inputs[0]["path"]
        try:
            return Path(src).read_text("utf-8", errors="replace")
        except Exception:
            raise ToolError("could not read that text file")
    return P.text(p, "text", None, 400_000)


@tool("pdf_from_text")
def pdf_from_text(p, inputs, outdir):
    """Markdown or plain text to PDF. Arabic is laid out right to left."""
    raw = _text_of(inputs, p)
    if not raw.strip():
        raise ToolError("there is no text to put in the PDF")
    is_md = P.flag(p, "markdown", True) and not inputs
    title = P.text(p, "title", "", 200)
    size = PAGE[P.choice(p, "page_size", list(PAGE.keys()), "a4")]
    margin = int(P.num(p, "margin_mm", default=18, lo=0, hi=60, integer=True))
    font_px = int(P.num(p, "font_size", default=13, lo=8, hi=28, integer=True))
    rtl = P.flag(p, "rtl", bool(ARABIC.search(raw)))

    if is_md:
        try:
            import markdown

            body = markdown.markdown(raw, extensions=["extra", "tables", "sane_lists"])
        except ImportError:
            body = "<pre>" + html_mod.escape(raw) + "</pre>"
    else:
        body = "<pre>" + html_mod.escape(raw) + "</pre>"

    css = """
    @page { size: %s; margin: %dmm; }
    body { font-family: "Noto Kufi Arabic", "DejaVu Sans", sans-serif; font-size: %dpx;
           line-height: 1.75; direction: %s; text-align: %s; color: #14181f; }
    h1, h2, h3 { line-height: 1.4; margin: 0.6em 0 0.35em; }
    pre { white-space: pre-wrap; font-family: "DejaVu Sans Mono", monospace; font-size: 0.9em; }
    table { border-collapse: collapse; } td, th { border: 1px solid #bbb; padding: 4px 8px; }
    code { font-family: "DejaVu Sans Mono", monospace; }
    """ % (size, margin, font_px, "rtl" if rtl else "ltr", "right" if rtl else "left")
    doc = ("<!doctype html><html><head><meta charset='utf-8'><title>%s</title><style>%s</style></head>"
           "<body>%s</body></html>" % (html_mod.escape(title), css, body))

    out = outdir / ("document-%s.pdf" % time.strftime("%Y%m%d-%H%M%S"))
    try:
        from weasyprint import HTML

        HTML(string=doc).write_pdf(str(out))
    except ImportError:
        raise ToolError("the PDF renderer is not installed in this job")
    except Exception as e:  # noqa: BLE001
        raise ToolError("could not build the PDF: %s" % str(e)[:200])
    if not out.exists() or out.stat().st_size == 0:
        raise ToolError("the PDF came out empty")
    return {"outputs": [{"path": out, "name": out.name, "mime": "application/pdf"}],
            "meta": {"page_size": size, "rtl": rtl, "bytes": out.stat().st_size,
                     "source": "markdown" if is_md else "text"}}


@tool("image_to_pdf")
def image_to_pdf(p, inputs, outdir):
    """One PDF out of one or more pictures, one per page."""
    if not inputs:
        raise ToolError("image_to_pdf needs at least one picture")
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise ToolError("the image library is not installed in this job")
    pages = []
    for item in inputs:
        try:
            img = Image.open(item["path"])
            img.load()
        except Exception:
            raise ToolError("%s is not a picture I can open" % item["name"])
        img = ImageOps.exif_transpose(img).convert("RGB")
        if max(img.size) > 4000:
            ratio = 4000 / float(max(img.size))
            img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)
        pages.append(img)
    out = outdir / "images.pdf"
    pages[0].save(str(out), "PDF", save_all=True, append_images=pages[1:], resolution=150.0)
    for page in pages:
        page.close()
    return {"outputs": [{"path": out, "name": "images.pdf", "mime": "application/pdf"}],
            "meta": {"pages": len(pages), "bytes": out.stat().st_size}}


def _fix_span_runs(text):
    """Move a number or a Latin word out of the front of a visual-order span.

    WeasyPrint stores a span like "2026 هذا تقرير" - the number sits at the left
    edge of the run, which for a right-to-left line is its logical end. A span
    stored in reading order never looks like this, which is why the caller only
    asks for it when the producer is known to store drawing order.
    """
    import bidi_text as B

    runs = []
    for ch in text:
        d = B._cls(ch)
        if runs and runs[-1]["dir"] == d:
            runs[-1]["text"] += ch
        else:
            runs.append({"dir": d, "text": ch})
    if len(runs) < 2 or runs[0]["dir"] != "L":
        return text
    if not any(r["dir"] == "R" for r in runs[1:]):
        return text
    head = runs[0]["text"].strip()
    rest = "".join(r["text"] for r in runs[1:]).strip()
    return rest + " " + head


def _logical_lines(pdf_path):
    """Every line of the PDF in reading order, with its size and direction."""
    try:
        import pymupdf
    except ImportError:
        raise ToolError("the PDF reader is not installed in this job")
    import bidi_text as B

    doc = pymupdf.open(str(pdf_path))
    producer = str((doc.metadata or {}).get("producer") or "").lower()
    # Only WeasyPrint is known to store a span's runs in drawing order.
    visual_spans = "weasyprint" in producer
    lines = []
    for page in doc:
        for block in page.get_text("dict")["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block.get("lines") or []:
                spans = line.get("spans") or []
                if not spans:
                    continue
                rtl = B.has_rtl("".join(s.get("text", "") for s in spans))
                ordered = sorted(spans, key=lambda s: s["bbox"][0], reverse=bool(rtl))
                text = ""
                for span in ordered:
                    piece = span.get("text", "")
                    if visual_spans:
                        piece = _fix_span_runs(piece)
                    text += piece
                text = text.strip()
                if not text:
                    continue
                size = max(float(s.get("size") or 0) for s in spans)
                lines.append({"text": text, "size": size, "rtl": rtl})
    doc.close()
    return lines


@tool("pdf_to_word")
def pdf_to_word(p, inputs, outdir):
    """PDF to an editable Word file, with Arabic in reading order."""
    if len(inputs) != 1:
        raise ToolError("pdf_to_word takes exactly one PDF")
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml.ns import qn
        from docx.shared import Pt
    except ImportError:
        raise ToolError("the Word writer is not installed in this job")

    lines = _logical_lines(inputs[0]["path"])
    if not lines:
        raise ToolError("no text came out of that PDF; it may be a scan")

    sizes = sorted(l["size"] for l in lines if l["size"] > 0)
    body = sizes[len(sizes) // 2] if sizes else 10.0
    document = Document()
    pending_bullet = False
    for item in lines:
        text = item["text"]
        if text in ("•", "-", "·"):
            pending_bullet = True
            continue
        paragraph = document.add_paragraph()
        if item["size"] >= body * 1.25 and len(text) < 120:
            paragraph.style = document.styles["Heading 1"]
        if pending_bullet:
            text = "• " + text
            pending_bullet = False
        run = paragraph.add_run(text)
        run.font.size = Pt(round(item["size"] * 0.75, 1) if item["size"] else 11)
        if item["rtl"]:
            # Word lays the paragraph out right to left only when it is told to,
            # and each run has to be marked right-to-left as well.
            paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            p_pr = paragraph._p.get_or_add_pPr()
            p_pr.append(p_pr.makeelement(qn("w:bidi"), {}))
            r_pr = run._element.get_or_add_rPr()
            r_pr.append(r_pr.makeelement(qn("w:rtl"), {}))
    if not document.paragraphs:
        raise ToolError("the Word file came out empty; the PDF may be a scan")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = outdir / ("document-%s.docx" % stamp)
    document.save(str(out))
    return {"outputs": [{"path": out, "name": out.name,
                         "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}],
            "meta": {"bytes": out.stat().st_size, "paragraphs": len(document.paragraphs),
                     "rtl": any(l["rtl"] for l in lines)}}


@tool("word_to_pdf")
def word_to_pdf(p, inputs, outdir):
    """Word, or anything LibreOffice opens, to PDF."""
    if len(inputs) != 1:
        raise ToolError("word_to_pdf takes exactly one document")
    profile = Path(os.environ.get("TMPDIR", "/tmp")) / "lo-profile"
    profile.mkdir(parents=True, exist_ok=True)
    cmd = [SOFFICE, "--headless", "--norestore", "--nolockcheck", "--nodefault",
           "-env:UserInstallation=file://%s" % profile,
           "--convert-to", "pdf", "--outdir", str(outdir), str(inputs[0]["path"])]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise ToolError("the conversion ran past the time limit for this job")
    except FileNotFoundError:
        raise ToolError("the document converter is not installed in this job")
    produced = list(outdir.glob("*.pdf"))
    if r.returncode != 0 or not produced:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-2:]
        raise ToolError("could not convert that document: " + " | ".join(tail)[:300])
    # A name taken from the input would be Arabic, and the worker keeps only
    # ASCII: give it a neutral name with a timestamp and let the app name the file.
    out = produced[0]
    renamed = outdir / ("document-%s.pdf" % time.strftime("%Y%m%d-%H%M%S"))
    if out != renamed:
        out.replace(renamed)
        out = renamed
    return {"outputs": [{"path": out, "name": out.name, "mime": "application/pdf"}],
            "meta": {"bytes": out.stat().st_size}}


@tool("pdf_merge")
def pdf_merge(p, inputs, outdir):
    """Several PDFs into one, in the order they were given."""
    if len(inputs) < 2:
        raise ToolError("pdf_merge needs at least two PDFs")
    try:
        from pypdf import PdfWriter, PdfReader
    except ImportError:
        raise ToolError("the PDF library is not installed in this job")
    writer = PdfWriter()
    pages = 0
    for item in inputs:
        try:
            reader = PdfReader(item["path"])
        except Exception:
            raise ToolError("%s is not a PDF I can open" % item["name"])
        if reader.is_encrypted:
            raise ToolError("%s is locked with a password" % item["name"])
        for page in reader.pages:
            writer.add_page(page)
            pages += 1
    out = outdir / ("merged-%s.pdf" % time.strftime("%Y%m%d-%H%M%S"))
    with open(out, "wb") as handle:
        writer.write(handle)
    if not out.exists() or out.stat().st_size == 0:
        raise ToolError("the merged PDF came out empty")
    return {"outputs": [{"path": out, "name": out.name, "mime": "application/pdf"}],
            "meta": {"files": len(inputs), "pages": pages, "bytes": out.stat().st_size}}
