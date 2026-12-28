"""Android: build a debug APK from a project the user sent as a zip.

The build runs the project's own Gradle build, which means the project's own
build scripts run on this machine. That is inherent to building an APK and it
is the same trust a person gives a project by building it themselves; nothing
is published and nothing is signed with a real key.

The runner image already carries the JDK and the Android SDK. The tool finds
them, points Gradle at them, and copies the debug APK it produced into the
job's output folder.
"""
import os
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

import params as P
from registry import ToolError, tool

# Only debug builds. A release build would want a signing key, and this tool
# deliberately has none: the app that comes back is installable and unsigned
# for the store, which is exactly what a build-and-preview cycle needs.
TASKS = {"assembleDebug": "assembleDebug", ":app:assembleDebug": "assembleDebug"}
BUILD_TIMEOUT = 1500
MAX_UNPACKED = 512 * 1024 * 1024
SDK_CANDIDATES = ["/usr/local/lib/android/sdk", str(Path.home() / "Android" / "Sdk")]


def _java_home():
    """A JDK the Android Gradle plugin accepts, preferring 17 then 21.

    AGP 8 refuses to run on an older JDK, and the image ships several, so pick
    one explicitly rather than trusting whatever java happens to be first.
    """
    for name in ("JAVA_HOME_17_X64", "JAVA_HOME_21_X64", "JAVA_HOME"):
        path = os.environ.get(name)
        if path and Path(path, "bin", "java").exists():
            return path
    root = Path("/usr/lib/jvm")
    if root.is_dir():
        for pattern in ("*17*", "*21*"):
            for cand in sorted(root.glob(pattern)):
                if Path(cand, "bin", "java").exists():
                    return str(cand)
    return None


def _sdk_root():
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        path = os.environ.get(name)
        if path and Path(path).is_dir():
            return path
    for cand in SDK_CANDIDATES:
        if Path(cand).is_dir():
            return cand
    return None


def _unzip(src, dest):
    """Unpack with the two guards that matter: no paths outside dest, no zip bombs."""
    total = 0
    with zipfile.ZipFile(src) as z:
        for info in z.infolist():
            name = info.filename
            if name.startswith("__MACOSX/") or name.endswith("/"):
                continue
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest.resolve()) + os.sep):
                raise ToolError("that zip contains a path that points outside the project")
            total += info.file_size
            if total > MAX_UNPACKED:
                raise ToolError("that project unpacks to more than 512 MB")
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as r, open(target, "wb") as w:
                shutil.copyfileobj(r, w)
    return total


def _project_root(base):
    """The folder holding settings.gradle, at the root or one or two levels down."""
    for depth in (0, 1, 2):
        for cand in sorted(base.glob("/".join(["*"] * depth) + ("/settings.gradle*" if depth else "settings.gradle*"))):
            if cand.is_file():
                return cand.parent
    return None


def _gradle_command(root):
    wrapper = root / "gradlew"
    if wrapper.exists():
        try:
            wrapper.chmod(0o755)
        except OSError:
            pass
        return [str(wrapper)]
    found = shutil.which("gradle")
    if found:
        return [found]
    return None


def _tail(text, limit=400):
    """The part of a Gradle failure a person can act on."""
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if "What went wrong" in line or line.startswith("FAILURE:"):
            return " | ".join(l.strip() for l in lines[i:i + 6] if l.strip())[:limit]
    return " | ".join(l.strip() for l in lines[-6:] if l.strip())[:limit]


@tool("android_build")
def android_build(p, inputs, outdir):
    """Build a debug APK from an Android project sent as a zip."""
    if len(inputs) != 1:
        raise ToolError("android_build takes exactly one zip of the project")
    asked = P.text(p, "task", "assembleDebug", 40) or "assembleDebug"
    if asked not in TASKS:
        raise ToolError("this tool builds debug APKs only; task must be assembleDebug")
    task = TASKS[asked]

    src = Path(inputs[0]["path"])
    if not zipfile.is_zipfile(src):
        raise ToolError("that file is not a zip; send the project folder as a zip")

    java = _java_home()
    if not java:
        raise ToolError("no JDK the Android build accepts is installed in this job")
    sdk = _sdk_root()
    if not sdk:
        raise ToolError("the Android SDK is not installed in this job")

    work = outdir.parent / "android-work"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    _unzip(src, work)

    root = _project_root(work)
    if not root:
        raise ToolError("that zip has no settings.gradle at its root, so it is not an Android project")
    gradle = _gradle_command(root)
    if not gradle:
        raise ToolError("the project has no Gradle wrapper and this job has no Gradle to fall back on")

    env = dict(os.environ)
    env.update({
        "JAVA_HOME": java,
        "ANDROID_HOME": sdk,
        "ANDROID_SDK_ROOT": sdk,
        "GRADLE_USER_HOME": env.get("GRADLE_USER_HOME") or str(Path.home() / ".gradle"),
        "ANDROID_USER_HOME": str(work / ".android"),
        "TERM": "dumb",
    })
    cmd = gradle + [task, "--no-daemon", "--console=plain", "--stacktrace",
                    "-Dorg.gradle.jvmargs=-Xmx3g -Dfile.encoding=UTF-8"]
    started = time.time()
    try:
        r = subprocess.run(cmd, cwd=str(root), env=env, capture_output=True, text=True, timeout=BUILD_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ToolError("the build ran past 25 minutes and was stopped")
    except OSError as e:
        raise ToolError("could not start Gradle: %s" % str(e)[:200])
    took = int(time.time() - started)
    log = (r.stdout or "") + "\n" + (r.stderr or "")
    if r.returncode != 0:
        raise ToolError("the build failed after %ds: %s" % (took, _tail(log)))

    apks = [a for a in root.glob("**/build/outputs/apk/**/*.apk") if a.is_file()]
    if not apks:
        raise ToolError("the build finished but produced no APK; the project may not have an application module")
    apks.sort(key=lambda a: (0 if "debug" in a.name else 1, -a.stat().st_size))
    apk = apks[0]

    # An APK is a zip; if it opens and holds the two things every APK holds,
    # the file is a real build output rather than something empty or truncated.
    try:
        with zipfile.ZipFile(apk) as z:
            names = z.namelist()
    except zipfile.BadZipFile:
        raise ToolError("the build wrote an APK that is not a valid zip")
    if "AndroidManifest.xml" not in names:
        raise ToolError("the built file has no AndroidManifest.xml inside, so it is not a real APK")
    dexes = [n for n in names if n.endswith(".dex")]
    if not dexes:
        raise ToolError("the built file has no classes.dex inside, so it holds no code")

    out = outdir / ("android-%s.apk" % time.strftime("%Y%m%d-%H%M%S"))
    shutil.copyfile(apk, out)
    return {"outputs": [{"path": out, "name": out.name, "mime": "application/vnd.android.package-archive"}],
            "meta": {"task": task, "bytes": out.stat().st_size, "build_seconds": took,
                     "dex_files": len(dexes), "jdk": Path(java).name,
                     "sdk": sdk, "apk_from": str(apk.relative_to(root))}}
