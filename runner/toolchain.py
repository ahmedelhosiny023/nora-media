"""Which versions to build with, kept current instead of pinned forever.

The versions are read from the projects that publish them - Google's Maven for
the Android plugin and the AndroidX libraries, Maven Central for Kotlin, and
Gradle's own version service - once a day, then cached. A build uses the newest
stable set it finds; if that set does not build, the last set known to work is
used instead and the result says so, so an update can never quietly break the
loop.

Prereleases are never chosen: an alpha of the Android plugin is not a thing to
put under someone's app.
"""
import json
import os
import re
import time
import urllib.request
from pathlib import Path

CACHE = Path.home() / ".cache" / "nora-media" / "toolchain.json"
CACHE_SECONDS = 24 * 3600

GOOGLE = "https://dl.google.com/dl/android/maven2"
MAVEN = "https://repo1.maven.org/maven2"

SOURCES = {
    "agp": GOOGLE + "/com/android/tools/build/gradle/maven-metadata.xml",
    "core_ktx": GOOGLE + "/androidx/core/core-ktx/maven-metadata.xml",
    "activity_compose": GOOGLE + "/androidx/activity/activity-compose/maven-metadata.xml",
    "compose_bom": GOOGLE + "/androidx/compose/compose-bom/maven-metadata.xml",
    "kotlin": MAVEN + "/org/jetbrains/kotlin/kotlin-gradle-plugin/maven-metadata.xml",
}
GRADLE_CURRENT = "https://services.gradle.org/versions/current"

# What the tools were last proven with. The fallback when a newer set fails.
KNOWN_GOOD = {
    "agp": "8.7.3",
    "kotlin": "2.0.21",
    "compose_bom": "2024.10.01",
    "core_ktx": "1.13.1",
    "activity_compose": "1.9.3",
    "gradle": "8.9",
}

PRERELEASE = re.compile(r"-(alpha|beta|rc|dev|snapshot|preview|eap)", re.I)
VERSION = re.compile(r"<version>([^<]+)</version>")


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "nora-media-runner/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _newest(text):
    """The newest stable version in a maven-metadata file, or None."""
    versions = [v.strip() for v in VERSION.findall(text)]
    stable = [v for v in versions if not PRERELEASE.search(v)]
    if not stable:
        return None

    def key(v):
        parts = re.findall(r"\d+", v)[:4]
        return tuple(int(p) for p in parts) + (0,) * (4 - len(parts))

    return sorted(stable, key=key)[-1]


def _gradle_current():
    text = _get(GRADLE_CURRENT)
    try:
        return json.loads(text).get("version")
    except Exception:  # noqa: BLE001
        m = (re.search(r'"version"\s*:\s*"([^"]+)"', text)
             or re.search(r"^version:\s*([0-9][\w.\-]*)", text, re.M))
        return m.group(1) if m else None


def _fetch_latest():
    found = {}
    for name, url in SOURCES.items():
        try:
            found[name] = _newest(_get(url))
        except Exception:  # noqa: BLE001
            found[name] = None
    try:
        found["gradle"] = _gradle_current()
    except Exception:  # noqa: BLE001
        found["gradle"] = None
    return {k: (v or KNOWN_GOOD.get(k)) for k, v in found.items()}


def _shaped(versions):
    """Add what the versions imply about the build files.

    The Android plugin 9 carries Kotlin inside it: applying the Kotlin plugin
    beside it fails the build outright, so it is dropped from the template for
    that generation and up.
    """
    out = dict(versions)
    major = 0
    try:
        major = int(str(out.get("agp", "0")).split(".")[0])
    except ValueError:
        major = 0
    out["kotlin_plugin"] = major < 9
    out["agp_major"] = major
    return out


def _pinned(versions):
    """A version pinned by environment, for an operator or for a test.

    NORA_AGP and NORA_GRADLE exist so a specific pair can be forced without a
    code change: to hold a known-good set while a newer one is investigated, or
    to prove the fallback path. Anything set here wins over what was read.
    """
    out = dict(versions)
    if os.environ.get("NORA_AGP"):
        out["agp"] = os.environ["NORA_AGP"].strip()
    if os.environ.get("NORA_GRADLE"):
        out["gradle"] = os.environ["NORA_GRADLE"].strip()
    return _shaped(out) if out.get("agp") else out


def latest(refresh=False):
    """The newest stable set, cached for a day so a build does not wait on it."""
    if not refresh and CACHE.exists():
        try:
            data = json.loads(CACHE.read_text("utf-8"))
            if time.time() - data.get("at", 0) < CACHE_SECONDS:
                return _pinned(data["versions"])
        except Exception:  # noqa: BLE001
            pass
    versions = _shaped(_fetch_latest())
    try:
        # Cache what was read, never a pinned value: a pin is for this run only.
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps({"at": time.time(), "versions": versions}), "utf-8")
    except OSError:
        pass
    return _pinned(versions)


def known_good():
    return _shaped(KNOWN_GOOD)


def candidates(refresh=False):
    """Newest first, then the set last known to work, without duplicates."""
    pinned_gradle = (os.environ.get("NORA_GRADLE") or "").strip()
    out = []
    for v in (latest(refresh), known_good()):
        v = dict(v)
        if pinned_gradle:
            # Gradle is one download for the whole build, so a pinned Gradle
            # applies to every candidate; NORA_AGP only forces the newest set.
            v["gradle"] = pinned_gradle
        if v not in out:
            out.append(v)
    return out


def describe(v):
    return "AGP %s, Kotlin %s, Compose BOM %s, Gradle %s" % (
        v.get("agp"), v.get("kotlin"), v.get("compose_bom"), v.get("gradle"))
