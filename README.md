# nora-media

The heavy media tools for NORA AI. Everything here runs on GitHub Actions' free
runner, is dispatched by the worker, and costs nothing: no card, no paid API.

The app keeps the instant work on the phone (resize, crop, compress, convert).
Everything that needs a model or ffmpeg runs here, one job at a time.

## Tools

| tool | what it does | runs on |
| --- | --- | --- |
| `image_cutout` | background removal, transparent PNG or a solid background | rembg |
| `image_upscale` | 2x or 4x enlargement | Real-ESRGAN |
| `video_cut` | cut a piece by start + duration/end | ffmpeg |
| `video_join` | join 2-8 clips, normalising size, fps and audio | ffmpeg |
| `video_compress` | smaller file, by quality or by target MB | ffmpeg |
| `video_convert` | mp4 / webm / mov / mkv / gif | ffmpeg |
| `video_extract_audio` | mp3 / m4a / aac / wav / opus | ffmpeg |
| `video_burn_subtitles` | burn subtitles in, with Arabic shaping and RTL | ffmpeg + libass |
| `audio_transcribe` | speech to text with word timings: SRT, JSON, txt | faster-whisper |
| `pdf_from_text` | text or markdown to PDF, Arabic laid out right to left | WeasyPrint |
| `image_to_pdf` | one or more pictures into one PDF, one per page | Pillow |
| `pdf_to_word` | PDF to an editable Word file | pdf2docx |
| `word_to_pdf` | Word to PDF | LibreOffice |
| `site_screenshot` | a public page opened in a real browser, viewport and full-page PNGs | Playwright + Chromium |
| `rife_interpolate` | more frames per second, or smooth slow motion | RIFE (rife-ncnn-vulkan) |
| `auto_editor` | cuts the silence and dead air out of a talking clip | auto-editor, or ffmpeg |

## Licences

Every component allows his personal use. Checked against the projects
themselves, not from memory.

| component | licence | used for |
| --- | --- | --- |
| ffmpeg | GPL build on the runner | all video and audio work, as a command-line tool |
| rembg | MIT (code) | background removal |
| u2net weights | Apache-2.0 (U-2-Net, Xuebin Qin) | the default cutout model |
| Real-ESRGAN | BSD-3-Clause (code and weights) | upscaling |
| spandrel | MIT | loading the Real-ESRGAN weights without basicsr |
| PyTorch, torchvision | BSD-3-Clause | running the upscaling model on the CPU |
| faster-whisper | MIT | speech recognition |
| Whisper weights | MIT (OpenAI) | the model faster-whisper runs |
| Noto Kufi Arabic, Noto Naskh Arabic | SIL Open Font License 1.1 | subtitle text |
| WeasyPrint | BSD-3-Clause | text and markdown to PDF |
| pdf2docx | MIT | PDF to Word |
| markdown | BSD-3-Clause | markdown to HTML for the PDF |
| LibreOffice | MPL-2.0 | Word to PDF |
| Playwright | Apache-2.0 | driving the browser for a screenshot |
| Chromium (Playwright build) | BSD-3-Clause | the browser itself |
| Pillow | MIT-CMU | pictures into a PDF |
| rife-ncnn-vulkan | MIT | frame interpolation |
| auto-editor | Unlicense (public domain) | silence removal |

Notes on two of these:

- rembg's maintainer states in the project that its MIT licence covers the code
  only and that `u2net.onnx` keeps the upstream Apache-2.0 terms. Apache-2.0
  permits his use, so nothing here is a problem, but the code and the weights
  are two different licences and the file says so.
- ffmpeg is run as a program, not linked into anything we ship, so its GPL build
  does not affect the app's own licensing.

No non-commercial weights and no hosted API that wants a card are used anywhere.

## Limits

- The screenshot tool only opens public addresses: the worker checks the URL
  before a job exists, and the runner checks every request the page makes, so a
  redirect or a subresource cannot reach a private address.
- 90 MB per input and per result, on the Actions path. The bytes live in
  Cloudflare KV split into 16 MB parts, streamed in and out one part at a time,
  because a single KV value holds 25 MiB. The ceilings are Cloudflare's 100 MB
  request body and the free KV allowance: 1 GB of storage, 1,000 writes a day,
  100,000 reads a day.
- Results over 6 MB are streamed up by the runner as themselves rather than
  base64, so a video never has to fit in the worker's memory.
- 1 GB a day across all jobs, so one large file cannot drain the free tier.

The chat path has its own caps, each set by what Gemini accepts: a message of
16,000 characters, an inline image of 14,000,000 base64 characters (about
10 MB), the same threshold for the switch to the Files API, 40,000,000 for
media that goes through the Files API, and 20,000,000 for a document. Gemini
refuses an inline request over 20 MB in total, file plus prompt plus history,
which is what the inline numbers are built around.
- Images on the phone path are capped at 2 MB, as in the rest of the worker.
- One job at a time, enforced in the worker.
- 30 minutes per job; the runner gives up first and reports a real error.

## Secrets

Two, and they are the only two:

| where | name | what |
| --- | --- | --- |
| GitHub repo secret | `MEDIA_HOOK_KEY` | the runner's key. Same value as the worker secret of the same name. |
| worker secret | `MEDIA_HOOK_KEY` | checked on every runner call. |
| worker secret | `GITHUB_TOKEN` | fine-grained token, `actions: write` on this one repo only. |
| worker variable or secret | `GITHUB_REPO` | `owner/nora-media`, the repo that holds this workflow |

| repo variable | `WORKER_URL` | the worker origin, e.g. `https://<worker-name>.<subdomain>.workers.dev`; required, there is no default |

The app never sees any of these. It only ever sends `APP_TOKEN`.

## Testing without the worker

    python runner/media_job.py --local /path/to/job

where the directory holds `manifest.json` and `inputs/`. Results land in `out/`.
`worker/test/media_smoke.mjs` runs the worker's media routes against a fake KV:

    node worker/test/media_smoke.mjs
