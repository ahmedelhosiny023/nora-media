# Apply

Two things to do: create the repo, then patch and deploy the worker. Neither
has been done; nothing here is live.

## 1. The repo

Create a public repo on the GitHub account that will run the jobs: `nora-media`. It is
public. Standard runners on a public repository are free with no monthly
minute allowance, so the private-repo 2,000-minute budget does not apply here.

This tree carries no name, address or phone number: the persona names no one,
and the privacy page points at the live page for contact details. Keep it that
way in anything you add.

Push the contents of this tree to the default branch (it must be `main` unless
you also set `GITHUB_REF` on the worker):

    .github/workflows/media.yml
    runner/media_job.py
    runner/registry.py
    runner/params.py
    runner/subtitles.py
    runner/video_ops.py
    runner/image_ops.py
    runner/upscale_ops.py
    runner/asr_ops.py
    runner/install.sh
    runner/requirements-image.txt
    runner/requirements-upscale.txt
    runner/requirements-asr.txt
    runner/requirements-docs.txt
    runner/requirements-web.txt
    runner/doc_ops.py
    runner/web_ops.py
    fonts/NotoKufiArabic-Regular.ttf
    fonts/NotoKufiArabic-Bold.ttf
    fonts/NotoNaskhArabic-Regular.ttf
    LICENSES/OFL-NotoFonts.txt
    README.md
    APPLY.md

Then, in Settings -> Secrets and variables -> Actions:

- Secret `MEDIA_HOOK_KEY`: 32 random bytes, hex. Generate with
  `openssl rand -hex 32`. The same value goes on the worker in step 2.
- Variable `WORKER_URL`: only if the worker is not on
  the worker origin, e.g. `https://<worker-name>.<subdomain>.workers.dev`.

The workflow has to be on the default branch before `workflow_dispatch` will
accept a call. Push it, then open the Actions tab once and run `media` by hand
with `job_id` = `test`, `tool` = `video_cut`. It will fail at the manifest fetch
(no such job) - that is the expected result and it proves the dispatch path
works end to end.

## 2. The worker

Three files:

- `worker/media.mjs` -> copy to `/workspace/nora/media.mjs`
- `worker/worker.mjs` -> a **reference copy only**. It is the patched file with
  the personal details removed, because this repository is public: the persona
  names no one and the privacy page points at the live page. Do not deploy this
  copy. Deploy the live worker with the patch applied.
- `worker/worker.media.patch` -> apply to the current `/workspace/nora/worker.mjs`
  with `patch -p0`. It is a zero-context diff against version d836d721, so it
  carries none of that file's contents; it applies by line number and assumes
  that exact version. Applying it reproduces the patched worker byte for byte,
  personal details included, because it only adds the media pieces.
- `worker/test/media_smoke.mjs` -> optional, `node test/media_smoke.mjs`

The patch is five small pieces: one import at the top, one route block before
the `/chat` fallthrough, the tool declarations behind `media_v2`, one branch in
the tool loop, and two fields in the chat response. The rate limiter, the token
check and the input caps are untouched - the media routes sit after the limiter
in `handle()`, so they count against the same windows.

Then set the worker secrets:

    wrangler secret put MEDIA_HOOK_KEY    # same value as the repo secret
    wrangler secret put GITHUB_TOKEN      # fine-grained, actions:write on nora-media only
    wrangler secret put GITHUB_REPO       # owner/nora-media

`wrangler secret put GITHUB_REPO` is fine as a secret; if you prefer a plain
variable in wrangler.toml, `[vars] GITHUB_REPO = "owner/nora-media"`
works the same.

Deploy. Then check, in this order:

1. `GET /health` -> 200, still `version:6`.
2. `GET /media/tools` with the app token -> the 13 tools, `max_bytes` 20971520.
3. `GET /media/tools` with no token -> 401.
4. `POST /media/blob` with a small base64 -> a `blob_id`.
5. `POST /media/job` with `{"tool":"image_cutout","params":{},"inputs":[{"blob_id":"..."}]}`
   -> a `job_id`. The GitHub run appears within a few seconds.
6. `GET /media/job/<id>` every few seconds -> `queued`, then `running`, then
   `done` with one output.
7. `GET /media/blob/<output blob_id>` -> the PNG.
8. `POST /media/job/<id>/ack` -> the output is deleted from KV.
9. **Upscaling, the one path not yet verified end to end.** Start an
   `image_upscale` job with a real photo around 1000 pixels on its long side,
   scale 2. It must come back with a picture at twice the size. This is the only
   tool that was never run on a runner: it passed locally on a small picture,
   and the tiled path for a big one has not run anywhere yet. If it fails, the
   job record says why and the runner log has the detail.
10. A `pdf_from_text` job with Arabic text, and a `site_screenshot` job against
   a public page, to see both new families land.

If step 5 returns 502, `GITHUB_TOKEN` or `GITHUB_REPO` is wrong; the job record
says which.

## What this does not touch

The app, the chat screen, the design, the existing routes, the persona, the
privacy page. The chat response gains two fields (`media_jobs`, `app_tool_call`)
and the model only sees the media tools when the app sends `media_v2: true`, so
an app build that knows nothing about this behaves exactly as it does today.
