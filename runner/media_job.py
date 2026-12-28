#!/usr/bin/env python3
"""NORA AI media job runner.

Runs inside one GitHub Actions job. It fetches the job manifest from the
worker, downloads the inputs, runs exactly one tool, and posts the result
back. The worker is the only thing that ever holds the app token; this
runner authenticates with MEDIA_HOOK_KEY and can only touch its own job.

Local mode, for testing without the worker:
    python media_job.py --local /tmp/job
where /tmp/job holds manifest.json and inputs/, and outputs land in out/.
"""
import argparse
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

def _worker_url():
    """The worker's origin, always from the repository variable.

    There is deliberately no built-in fallback: a hard-coded default once pointed at
    a hostname that later stopped existing, and a job that calls the wrong host fails
    with a confusing timeout instead of a clear message. WORKER_URL is set as a
    repository variable in the workflow.
    """
    url = (os.environ.get("WORKER_URL") or "").strip().rstrip("/")
    if not url:
        raise ToolError("WORKER_URL is not set on the repository")
    return url

MAX_RESULT_BYTES = 64 * 1024 * 1024
INLINE_RESULT_BYTES = 6 * 1024 * 1024
UA = "nora-media-runner/1"


def log(*a):
    print(*a, flush=True)


from registry import REGISTRY, ToolError, tool  # noqa: F401


class Client:
    def __init__(self, base, key):
        self.base = base.rstrip("/")
        self.key = key

    def _request(self, method, path, data=None, ctype="application/json", timeout=180):
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("authorization", "Bearer " + self.key)
        req.add_header("user-agent", UA)
        if data is not None:
            req.add_header("content-type", ctype)
        return urllib.request.urlopen(req, timeout=timeout)

    def get_json(self, path, retries=4):
        last = None
        for i in range(retries):
            try:
                with self._request("GET", path, timeout=60) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404, 410):
                    raise ToolError("the worker refused this job (%d)" % e.code)
                last = e
            except Exception as e:  # noqa: BLE001 - network flake, retry
                last = e
            time.sleep(2 + 3 * i)
        raise ToolError("could not reach the worker: %s" % last)

    def download(self, path, dest, retries=14):
        last = None
        for i in range(retries):
            try:
                with self._request("GET", path, timeout=300) as r, open(dest, "wb") as f:
                    while True:
                        chunk = r.read(262144)
                        if not chunk:
                            break
                        f.write(chunk)
                if dest.stat().st_size == 0:
                    raise ToolError("input file came back empty")
                return dest
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404):
                    raise ToolError("input is no longer available (%d)" % e.code)
                if e.code == 410:
                    # KV is eventually consistent: a part written seconds ago can
                    # still be missing in this datacentre. Give it up to a minute.
                    last = e
                    time.sleep(5)
                    continue
                last = e
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(2 + 3 * i)
        raise ToolError("could not download the input: %s" % last)

    def upload_file(self, path, file_path, name, mime, timeout=900):
        """Send a file as the request body, read off disk in blocks."""
        size = os.path.getsize(file_path)
        with open(file_path, "rb") as handle:
            req = urllib.request.Request(self.base + path, data=handle, method="POST")
            req.add_header("authorization", "Bearer " + self.key)
            req.add_header("user-agent", UA)
            req.add_header("content-type", "application/octet-stream")
            req.add_header("content-length", str(size))
            req.add_header("x-file-name", name)
            req.add_header("x-file-mime", mime)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))

    def post_json(self, path, obj, timeout=600):
        body = json.dumps(obj).encode("utf-8")
        with self._request("POST", path, body, "application/json", timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def delete(self, path):
        try:
            with self._request("DELETE", path, timeout=60) as r:
                return r.status
        except Exception as e:  # noqa: BLE001 - cleanup is best effort
            log("cleanup failed:", e)
            return None


def _needs_openpyxl(name):
    def missing(params, inputs, outdir):
        raise ToolError("%s needs openpyxl, and this job could not install it" % name)
    return missing


def load_tools():
    """Import the tool modules so they register themselves."""
    import android_ops  # noqa: F401
    import android_ui_ops  # noqa: F401
    import asr_ops  # noqa: F401
    import doc_ops  # noqa: F401
    import image_ops  # noqa: F401
    try:
        import sheet_ops  # noqa: F401
    except ModuleNotFoundError as e:
        # openpyxl is installed only for the sheet tools, so every other tool's
        # job has to keep working without it. If a sheet job is missing it, the
        # three names still exist and say so in one sentence.
        if (getattr(e, "name", "") or "") != "openpyxl":
            raise
        for _name in ("sheet_write", "sheet_edit", "sheet_read"):
            REGISTRY.setdefault(_name, _needs_openpyxl(_name))
    import smooth_ops  # noqa: F401
    import tool_install_ops  # noqa: F401
    import upscale_ops  # noqa: F401
    import video_motion  # noqa: F401
    import video_ops  # noqa: F401
    import web_ops  # noqa: F401
    return REGISTRY


def run_one(tool_name, params, inputs, outdir):
    fn = REGISTRY.get(tool_name)
    if not fn:
        raise ToolError("unknown tool: %s" % tool_name)
    return fn(params or {}, inputs, outdir)


def collect(result, outdir):
    outputs = []
    for item in result.get("outputs", []):
        p = Path(item["path"])
        if not p.exists() or p.stat().st_size == 0:
            raise ToolError("tool produced no output file")
        outputs.append(
            {
                "name": item.get("name") or p.name,
                "mime": item.get("mime") or "application/octet-stream",
                "path": str(p),
                "bytes": p.stat().st_size,
            }
        )
    if not outputs:
        raise ToolError("tool produced no output")
    return outputs


def run_remote():
    job_id = os.environ.get("JOB_ID", "").strip()
    if not job_id:
        raise ToolError("JOB_ID is missing")
    key = os.environ.get("MEDIA_HOOK_KEY", "").strip()
    if not key:
        raise ToolError("MEDIA_HOOK_KEY is not set on the repository")
    client = Client(_worker_url(), key)

    manifest = client.get_json("/media/job/%s/manifest" % job_id)
    tool_name = manifest.get("tool") or ""
    params = manifest.get("params") or {}
    declared = manifest.get("inputs") or []
    log("job %s tool=%s params=%s inputs=%d" % (job_id, tool_name, json.dumps(params, ensure_ascii=False), len(declared)))

    work = Path("work")
    (work / "in").mkdir(parents=True, exist_ok=True)
    (work / "out").mkdir(parents=True, exist_ok=True)
    inputs = []
    for i, item in enumerate(declared):
        name = os.path.basename(str(item.get("name") or ("input%d" % i))) or ("input%d" % i)
        dest = work / "in" / ("%02d_%s" % (i, name))
        client.download("/media/job/%s/input/%d" % (job_id, i), dest)
        inputs.append({"name": name, "mime": item.get("mime") or "", "path": dest, "bytes": dest.stat().st_size})
        log("input %d %s %d bytes" % (i, name, dest.stat().st_size))

    # The inputs are on disk now; free the worker's storage immediately.
    client.delete("/media/job/%s/input" % job_id)

    try:
        result = run_one(tool_name, params, inputs, work / "out")
        outputs = collect(result, work / "out")
    except Exception:
        client.delete("/media/job/%s/input" % job_id)
        raise

    total = sum(o["bytes"] for o in outputs)
    if total > MAX_RESULT_BYTES:
        raise ToolError("the result is %d MB, over the 64 MB limit; ask for a smaller target" % (total // (1024 * 1024)))

    payload_outputs = []
    for index, o in enumerate(outputs):
        if o["bytes"] > INLINE_RESULT_BYTES:
            # A video goes up as itself, streamed from disk: base64 would triple
            # the memory on both ends and the worker would have to hold it whole.
            client.upload_file("/media/job/%s/output/%d" % (job_id, index), o["path"], o["name"], o["mime"])
            payload_outputs.append({"uploaded": True, "index": index, "name": o["name"], "mime": o["mime"]})
        else:
            with open(o["path"], "rb") as f:
                payload_outputs.append({"name": o["name"], "mime": o["mime"],
                                        "base64": __import__("base64").b64encode(f.read()).decode("ascii")})
    body = {"status": "done", "meta": result.get("meta") or {}, "outputs": payload_outputs}
    client.post_json("/media/job/%s/result" % job_id, body)
    log("done: %s" % ", ".join("%s %d bytes" % (o["name"], o["bytes"]) for o in outputs))


def run_local(root):
    root = Path(root)
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    inputs = []
    for item in manifest.get("inputs", []):
        p = root / "inputs" / item["name"]
        inputs.append({"name": item["name"], "mime": item.get("mime", ""), "path": p, "bytes": p.stat().st_size})
    outdir = root / "out"
    outdir.mkdir(exist_ok=True)
    result = run_one(manifest["tool"], manifest.get("params") or {}, inputs, outdir)
    outputs = collect(result, outdir)
    print(json.dumps({"outputs": [{"name": o["name"], "mime": o["mime"], "bytes": o["bytes"]} for o in outputs],
                      "meta": result.get("meta") or {}}, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", help="directory holding manifest.json and inputs/, for testing")
    args = ap.parse_args()
    try:
        load_tools()
        if args.local:
            run_local(args.local)
        else:
            run_remote()
    except ToolError as e:
        log("TOOL ERROR: %s" % e)
        _report_failure(str(e))
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        log("UNEXPECTED ERROR: %s" % e)
        traceback.print_exc()
        _report_failure("the tool failed inside the runner; the job log has the detail")
        sys.exit(1)


def _report_failure(message):
    """Tell the worker, so the app sees a real error instead of a timeout."""
    job_id = os.environ.get("JOB_ID", "").strip()
    key = os.environ.get("MEDIA_HOOK_KEY", "").strip()
    if not job_id or not key or os.environ.get("LOCAL_TEST"):
        return
    client = Client(_worker_url(), key)
    try:
        client.post_json("/media/job/%s/result" % job_id, {"status": "failed", "error": message[:300], "outputs": []})
        client.delete("/media/job/%s/input" % job_id)
    except Exception as e:  # noqa: BLE001
        log("could not report the failure to the worker:", e)


if __name__ == "__main__":
    main()
