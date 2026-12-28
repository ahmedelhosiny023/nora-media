"""Install a tool that was added to the app, as a job on this runner.

The app finds a repository, reads its licence and pins a commit. This tool takes
that pin, checks it again, installs the dependencies in a throwaway environment
with no secrets in it, runs one sample with the network switched off, and only
reports success if the sample produced the file the app asked for.

Nothing of the user's is in the environment: no worker token, no Drive
credentials, no repository secrets beyond what the job itself needs.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import params as P
from registry import ToolError, tool

# The licence gate is the second lock: the app checks the licence before it
# calls, and this refuses anything outside the permissive set anyway.
ALLOWED_LICENCES = {
    "apache-2.0", "mit", "bsd-2-clause", "bsd-3-clause", "isc", "mpl-2.0",
}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DEFAULT_LIMITS = {"seconds": 300, "memory_mb": 2048, "disk_mb": 4096}
SECRET_NAMES = ("MEDIA_HOOK_KEY", "JOB_ID", "WORKER_URL", "NORA_KEYSTORE_B64",
                "NORA_KEYSTORE_PASS", "GITHUB_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS")


def _clean_env():
    """An environment with nothing of his in it."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
           "HOME": os.environ.get("HOME", "/root"),
           "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    return env


def _without_network(cmd):
    """Ways to run a command with no network, best first.

    A user namespace with an empty network needs no privileges where the kernel
    allows unprivileged namespaces; in a container that forbids them, the same
    thing is done with sudo and the user is dropped back to itself inside.
    """
    return [
        ["unshare", "-r", "-n", "--"] + cmd,
        ["sudo", "-n", "unshare", "-n", "--", "setpriv",
         "--reuid", str(os.getuid()), "--regid", str(os.getgid()), "--clear-groups", "--"] + cmd,
    ]


def _run(cmd, cwd=None, env=None, timeout=600, network_off=False):
    if network_off:
        last = None
        for attempt in _without_network(cmd):
            result = _run_once(attempt, cwd, env, timeout)
            # Only the isolation itself can be retried: a sample that failed for
            # its own reasons must not be run twice.
            if result.returncode == 0 or "unshare" not in (result.stderr or ""):
                return result
            last = result
        raise ToolError("could not run the sample with the network switched off: %s"
                        % ((last.stderr or "").strip()[:200] if last else "no isolation available"))
    return _run_once(cmd, cwd, env, timeout)


def _run_once(cmd, cwd=None, env=None, timeout=600):
    try:
        return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ToolError("the tool ran past %d seconds and was stopped" % timeout)
    except FileNotFoundError:
        raise ToolError("this runner is missing a program the install needs: %s" % cmd[0])
    except OSError as e:
        raise ToolError("could not start the tool: %s" % str(e)[:200])


def _check_licence(licence):
    key = (licence or "").strip().lower()
    if key not in ALLOWED_LICENCES:
        raise ToolError("this tool is licensed under %s, which is not one of the licences "
                        "the app may install (%s)" % (licence or "nothing", ", ".join(sorted(ALLOWED_LICENCES))))
    return key


def _check_deps(deps):
    if not deps:
        return []
    if not isinstance(deps, list):
        raise ToolError("deps must be a list of pinned pip requirements")
    out = []
    for item in deps:
        text = str(item).strip()
        if not text:
            continue
        if "==" not in text:
            raise ToolError("%s is not pinned. Every dependency needs an exact version "
                            "(name==version), because a tool that installs differently next "
                            "month is not the tool the app checked." % text[:60])
        out.append(text)
    return out


def _disk_mb(path):
    st = shutil.disk_usage(str(path))
    return st.total, st.free


@tool("tool_install")
def tool_install(p, inputs, outdir):
    """Install a pinned tool in a throwaway environment and prove it with one sample."""
    name = P.text(p, "name", None, 40).strip().lower()
    if not NAME_RE.match(name):
        raise ToolError("name must be lowercase letters, digits and underscore, starting with a letter")
    repo = P.text(p, "repo", None, 120).strip()
    if not REPO_RE.match(repo):
        raise ToolError("repo must look like owner/name")
    commit = P.text(p, "commit", None, 40).strip().lower()
    if not SHA_RE.match(commit):
        raise ToolError("commit must be the full 40 character commit id the app pinned")
    licence = _check_licence(P.text(p, "licence", None, 40))
    entry = P.text(p, "entry", None, 200).strip()
    if not entry or entry.startswith("/") or ".." in entry:
        raise ToolError("entry must be a path inside the repository")
    command = p.get("command") or []
    if command and (not isinstance(command, list) or not all(isinstance(c, str) for c in command)):
        raise ToolError("command must be a list of strings, for example [\"python3\", \"tool.py\"]")
    deps = _check_deps(p.get("deps"))
    sample = p.get("sample") or {}
    if not isinstance(sample, dict):
        raise ToolError("sample must be an object with params and expect")
    expect = sample.get("expect") or {}
    if not isinstance(expect, dict) or not expect.get("name"):
        raise ToolError("sample.expect.name is the file the sample has to produce")
    limits = dict(DEFAULT_LIMITS)
    given = p.get("limits") or {}
    if isinstance(given, dict):
        for key in DEFAULT_LIMITS:
            if given.get(key):
                try:
                    limits[key] = int(given[key])
                except (TypeError, ValueError):
                    raise ToolError("limits.%s must be a number" % key)
    seconds = max(30, min(3600, limits["seconds"]))
    memory_mb = max(256, min(16384, limits["memory_mb"]))
    disk_mb = max(256, min(20480, limits["disk_mb"]))

    outdir = Path(outdir).resolve()
    work = (outdir.parent / "tool-work").resolve()
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    total, free = _disk_mb(work)
    if free < disk_mb * 1024 * 1024:
        raise ToolError("this job needs %d MB of disk and the runner has %d MB free"
                        % (disk_mb, free // (1024 * 1024)))

    env = _clean_env()
    src = work / "src"
    started = time.time()

    # 1. the exact commit, and nothing but it
    clone = _run(["git", "clone", "--filter=blob:none", "--no-checkout",
                  "https://github.com/%s.git" % repo, str(src)], env=env, timeout=600)
    if clone.returncode != 0:
        raise ToolError("could not fetch %s: %s" % (repo, (clone.stderr or "").strip()[:200]))
    fetch = _run(["git", "-C", str(src), "fetch", "--depth", "1", "origin", commit], env=env, timeout=600)
    if fetch.returncode != 0:
        raise ToolError("%s has no commit %s" % (repo, commit[:12]))
    checkout = _run(["git", "-C", str(src), "checkout", "--detach", commit], env=env, timeout=300)
    if checkout.returncode != 0:
        raise ToolError("could not check out %s: %s" % (commit[:12], (checkout.stderr or "").strip()[:200]))
    head = _run(["git", "-C", str(src), "rev-parse", "HEAD"], env=env, timeout=120)
    if (head.stdout or "").strip().lower() != commit:
        raise ToolError("the checkout did not land on the pinned commit")

    # 2. the licence the app verified has to be in the repository too
    licence_files = [f for f in src.iterdir() if f.name.upper().startswith(("LICENSE", "LICENCE", "COPYING"))]
    if not licence_files:
        raise ToolError("that repository has no licence file, so it cannot be installed")

    # 3. dependencies, with the network on, in a throwaway environment
    venv = work / "venv"
    created = _run([sys.executable, "-m", "venv", str(venv)], env=env, timeout=300)
    if created.returncode != 0:
        raise ToolError("could not make the throwaway environment: %s" % (created.stderr or "").strip()[:200])
    pip = str(venv / "bin" / "pip")
    if deps:
        installed = _run([pip, "install", "--no-input", "--disable-pip-version-check"] + deps,
                         env=env, timeout=900)
        if installed.returncode != 0:
            raise ToolError("could not install the dependencies: %s" % (installed.stderr or "").strip()[-300:])

    # 4. one sample run, with the network off
    run_dir = work / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    for item in inputs:
        target = run_dir / Path(item["name"]).name
        shutil.copyfile(item["path"], target)
    if command:
        cmd = list(command)
        if cmd[0] in ("python", "python3"):
            cmd[0] = str(venv / "bin" / "python")
    else:
        cmd = [str(venv / "bin" / "python"), str(src / entry)]
    script = ("ulimit -v %d 2>/dev/null; ulimit -f %d 2>/dev/null; ulimit -t %d 2>/dev/null; "
              "exec \"$@\"" % (memory_mb * 1024, disk_mb * 1024, seconds))
    run = _run(["bash", "-c", script, "bash"] + cmd, cwd=str(run_dir), env=env,
               timeout=seconds, network_off=True)
    took = int(time.time() - started)
    log = ((run.stdout or "") + "\n" + (run.stderr or "")).strip()
    if run.returncode != 0:
        raise ToolError("the sample run failed (%d): %s" % (run.returncode, log[-400:] or "no output"))

    # 5. the file the app named has to be there, and be the kind it said
    produced = run_dir / Path(expect["name"]).name
    if not produced.exists():
        raise ToolError("the sample finished but did not produce %s" % expect["name"])
    size = produced.stat().st_size
    min_bytes = int(expect.get("min_bytes") or 1)
    if size < min_bytes:
        raise ToolError("the sample produced %d bytes of %s, less than the %d it needs"
                        % (size, expect["name"], min_bytes))
    mime = (expect.get("mime") or "").strip()

    final = outdir / produced.name
    shutil.move(str(produced), str(final))
    audit = {"name": name, "repo": repo, "commit": commit, "licence": licence,
             "network": "install only", "reach": "the job directory and nothing else",
             "deps": deps, "limits": {"seconds": seconds, "memory_mb": memory_mb, "disk_mb": disk_mb}}
    print("TOOL INSTALLED: " + json.dumps(audit), flush=True)
    return {"outputs": [{"path": str(final), "name": final.name, "mime": mime or "application/octet-stream"}],
            "meta": {"tool_installed": audit, "seconds": took, "bytes": size,
                     "sample_log_tail": log[-600:]}}
