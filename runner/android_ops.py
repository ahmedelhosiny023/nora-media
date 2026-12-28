"""Android: scaffold a project around the app's own source, then build a debug APK.

The zip that arrives holds the app's source and resources, not a finished
Gradle project - no wrapper, no build files, often no manifest. So this tool
writes the project around whatever it was given: settings, plugin versions,
the app module, a manifest if the zip has none, then drops the source and the
resources in and runs Gradle.

The build runs the project's own Gradle build, which means the app's code is
compiled on this machine. That is inherent to building an APK, and it is the
same trust a person gives a project by building it themselves. The APK is
signed with the one key the runner holds, so a later build installs over an
earlier one, and nothing is published.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import params as P
import toolchain
from registry import ToolError, tool

AGP_VERSION = "8.7.3"
KOTLIN_VERSION = "2.0.21"
COMPOSE_BOM = "2024.10.01"
GRADLE_VERSION = "8.9"
GRADLE_URL = "https://services.gradle.org/distributions/gradle-%s-bin.zip" % GRADLE_VERSION
GRADLE_CACHE = Path.home() / ".cache" / "nora-media" / "gradle"

# The app gives this tool twenty minutes; stop a little before that so the
# failure reaches the app as a real error instead of a silent timeout.
BUILD_TIMEOUT = 1140
MAX_UNPACKED = 512 * 1024 * 1024
PACKAGE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


def _java_home():
    """A JDK the Android Gradle plugin accepts, preferring 17 then 21."""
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
    for cand in ("/usr/local/lib/android/sdk", str(Path.home() / "Android" / "Sdk")):
        if Path(cand).is_dir():
            return cand
    return None


def _ensure_platform(sdk, api):
    """Install the Android platform a bumped compileSdk needs, if it is missing.

    Gradle resolves the compile target when it builds the task graph, so a
    platform that is not installed shows up as "could not determine the
    dependencies of task ...", which says nothing about the real cause.
    """
    if (Path(sdk) / "platforms" / ("android-%d" % api)).is_dir():
        return True
    sdkmanager = None
    for cand in (Path(sdk) / "cmdline-tools" / "latest" / "bin" / "sdkmanager",
                 Path(sdk) / "tools" / "bin" / "sdkmanager"):
        if cand.exists():
            sdkmanager = str(cand)
            break
    if not sdkmanager:
        found = shutil.which("sdkmanager")
        sdkmanager = found
    if not sdkmanager:
        return False
    env = dict(os.environ)
    env["ANDROID_HOME"] = sdk
    env["ANDROID_SDK_ROOT"] = sdk
    try:
        r = subprocess.run([sdkmanager, "--install", "platforms;android-%d" % api],
                           input="y\n" * 20, capture_output=True, text=True, timeout=600, env=env)
    except Exception:  # noqa: BLE001
        return False
    return r.returncode == 0 and (Path(sdk) / "platforms" / ("android-%d" % api)).is_dir()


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


def _strip_single_dir(base):
    """A zip of a folder arrives with one wrapper folder; step into it."""
    entries = [e for e in base.iterdir() if e.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return base


def _project_root(base):
    for depth in (0, 1, 2):
        pattern = "/".join(["*"] * depth + ["settings.gradle*"]) if depth else "settings.gradle*"
        for cand in sorted(base.glob(pattern)):
            if cand.is_file():
                return cand.parent
    return None


# ---- the scaffold -----------------------------------------------------------

def _settings_kts():
    return """pluginManagement {
    repositories { google(); mavenCentral(); gradlePluginPortal() }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories { google(); mavenCentral() }
}
rootProject.name = "app"
include(":app")
"""


def _root_build_kts(tc):
    lines = ['plugins {', '    id("com.android.application") version "%s" apply false' % tc["agp"]]
    if tc.get("kotlin_plugin", True):
        lines.append('    id("org.jetbrains.kotlin.android") version "%s" apply false' % tc["kotlin"])
    lines.append('    id("org.jetbrains.kotlin.plugin.compose") version "%s" apply false' % tc["kotlin"])
    lines.append("}")
    return "\n".join(lines) + "\n"


def _app_build_kts(min_sdk, target_sdk, package, release, tc, compile_sdk=None, version_code=1):
    # Every build, debug or release, is signed with the one key the runner
    # holds. A debug build signed with a per-run debug key could never install
    # over an earlier build, and updating in place is the whole point.
    signing = """
    signingConfigs {
        create("personal") {
            // A key made once for this app's own builds. Not a store key.
            storeFile = file(System.getenv("NORA_KEYSTORE") ?: "")
            storePassword = System.getenv("NORA_KEYSTORE_PASS")
            keyAlias = "nora"
            keyPassword = System.getenv("NORA_KEYSTORE_PASS")
        }
    }
"""
    if release:
        build_type = """    buildTypes {
        debug { signingConfig = signingConfigs.getByName("personal") }
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            signingConfig = signingConfigs.getByName("personal")
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }
"""
    else:
        build_type = """    buildTypes {
        debug { signingConfig = signingConfigs.getByName("personal") }
        release { isMinifyEnabled = false }
    }
"""
    # The Android plugin 9 configures Kotlin itself; its older generations need
    # the Kotlin plugin and its options block. Emitting the block without the
    # plugin is a configuration error, so it follows the plugin.
    kotlin_options = '    kotlinOptions { jvmTarget = "17" }\n' if tc.get("kotlin_plugin", True) else ""
    plugins = ['    id("com.android.application")']
    if tc.get("kotlin_plugin", True):
        plugins.append('    id("org.jetbrains.kotlin.android")')
    # The Compose compiler is a Kotlin Gradle plugin of its own, and Kotlin 2
    # refuses buildFeatures.compose without it. The Android plugin 9 brings
    # Kotlin with it but not this plugin, so it is applied for both.
    plugins.append('    id("org.jetbrains.kotlin.plugin.compose")')
    return """plugins {
%s
}

android {
    namespace = "%s"
    compileSdk = %d
%s
    defaultConfig {
        applicationId = "%s"
        minSdk = %d
        targetSdk = %d
        versionCode = %d
        versionName = "1.0"
    }

%s
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

%s    buildFeatures { compose = true }
}

dependencies {
    implementation("androidx.core:core-ktx:%s")
    implementation("androidx.activity:activity-compose:%s")
    implementation(platform("androidx.compose:compose-bom:%s"))
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.material3:material3")
}
""" % ("\n".join(plugins), package, compile_sdk or target_sdk, signing, package, min_sdk, target_sdk, int(version_code), build_type,
       kotlin_options, tc["core_ktx"], tc["activity_compose"], tc["compose_bom"])


def _manifest_xml(package, app_name, activity=".MainActivity"):
    label = app_name.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")
    return """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <application
        android:label="%s"
        android:theme="@android:style/Theme.Material.Light.NoActionBar">
        <activity android:name="%s" android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
""" % (label, activity)


TEMPLATE_OWNED = {"AndroidManifest.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
                  "settings.gradle.kts", "gradle.properties", "gradlew", "gradlew.bat", "gradle"}


ACTIVITY_RE = re.compile(r"class\s+(\w+)\s*:\s*(?:ComponentActivity|AppCompatActivity|Activity)\b")


def _launcher_activity(sources):
    """The activity the generated manifest should open.

    The app writes its own class; the template owns the manifest, so point the
    manifest at the activity the source declares. A class named other than
    MainActivity would otherwise build into an APK with nothing to launch.
    """
    for f in sources:
        try:
            text = f.read_text("utf-8", errors="replace")
        except OSError:
            continue
        m = ACTIVITY_RE.search(text)
        if m:
            return "." + m.group(1)
    return ".MainActivity"


def _merge_tree(src, dest, skip=()):
    dest.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name == "__MACOSX" or item.name in skip or item.name == "build":
            continue
        target = dest / item.name
        if item.is_dir():
            _merge_tree(item, target, skip)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _place_app(tree, main_dir, package):
    """Put the app's own source, resources and manifest where the scaffold expects them."""
    main_dir.mkdir(parents=True, exist_ok=True)
    marks = ("java", "kotlin", "res", "assets", "AndroidManifest.xml")
    skip = TEMPLATE_OWNED
    for cand in ("app/src/main", "src/main", "main"):
        d = tree / cand
        if d.is_dir() and any((d / m).exists() for m in marks):
            _merge_tree(d, main_dir, skip)
            return
    if any((tree / m).exists() for m in marks):
        _merge_tree(tree, main_dir, skip)
        return

    # Loose source files: keep a package-shaped folder path, and put bare files
    # into the package the caller named.
    pkg_path = Path(*package.split("."))
    for f in sorted(list(tree.rglob("*.kt")) + list(tree.rglob("*.java"))):
        if "build" in f.parts:
            continue
        parent = f.parent.relative_to(tree)
        if len(parent.parts) >= 2 and all(re.fullmatch(r"[a-z][a-z0-9_]*", p) for p in parent.parts):
            dest_dir = main_dir / "java" / parent
        else:
            dest_dir = main_dir / "java" / pkg_path
        dest_dir.mkdir(parents=True, exist_ok=True)
        if not (dest_dir / f.name).exists():
            shutil.copy2(f, dest_dir / f.name)


def _scaffold(tree, work, package, app_name, min_sdk, target_sdk, activity=".MainActivity", release=False, tc=None,
              compile_sdk=None, version_code=1):
    root = work / "project"
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    main_dir = root / "app" / "src" / "main"
    main_dir.mkdir(parents=True, exist_ok=True)
    (root / "settings.gradle.kts").write_text(_settings_kts(), "utf-8")
    (root / "build.gradle.kts").write_text(_root_build_kts(tc), "utf-8")
    props = ("org.gradle.jvmargs=-Xmx3g -Dfile.encoding=UTF-8\n"
             "android.useAndroidX=true\n"
             "kotlin.code.style=official\n")
    if release:
        props += "android.enableR8.fullMode=true\n"
    (root / "gradle.properties").write_text(props, "utf-8")
    (root / "app" / "build.gradle.kts").write_text(
        _app_build_kts(min_sdk, target_sdk, package, release, tc, compile_sdk, version_code), "utf-8")
    (root / "app" / "proguard-rules.pro").write_text("# No extra rules: Compose and AndroidX ship their own.\n", "utf-8")
    _place_app(tree, main_dir, package)
    if not (main_dir / "AndroidManifest.xml").exists():
        (main_dir / "AndroidManifest.xml").write_text(_manifest_xml(package, app_name, activity), "utf-8")
    return root


# ---- gradle -----------------------------------------------------------------

KEYSTORE_PASS = "nora-personal-use"
KEYSTORE_PATH = Path.home() / ".cache" / "nora-media" / "android" / "personal.p12"
VERSION_CODES = Path.home() / ".cache" / "nora-media" / "android" / "version_codes.json"


def _keystore_pass():
    return (os.environ.get("NORA_KEYSTORE_PASS") or "").strip() or KEYSTORE_PASS


def _make_keystore(path, password):
    path.parent.mkdir(parents=True, exist_ok=True)
    keytool = shutil.which("keytool")
    if not keytool:
        home = _java_home()
        if home:
            keytool = str(Path(home, "bin", "keytool"))
    if not keytool or not Path(keytool).exists():
        raise ToolError("no keytool on this runner, so a build cannot be signed")
    cmd = [keytool, "-genkeypair", "-noprompt", "-storetype", "PKCS12",
           "-keystore", str(path), "-alias", "nora", "-keyalg", "RSA", "-keysize", "2048",
           "-validity", "10950", "-storepass", password, "-keypass", password,
           "-dname", "CN=NORA Personal Build, O=NORA, C=EG"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as e:  # noqa: BLE001
        raise ToolError("could not make a signing key: %s" % str(e)[:200])
    if r.returncode != 0 or not path.exists():
        raise ToolError("could not make a signing key: %s" % ((r.stderr or "").strip()[:200]))
    return str(path)


def _ensure_keystore():
    """The one key every build is signed with, from the repository secret.

    Android refuses to install an update signed with a different key, so this
    key is made once and never regenerated: it arrives as a base64 secret and is
    written to a file for Gradle. A cache copy is kept as a fallback for local
    runs, but the secret is the source of truth.
    """
    if os.environ.get("NORA_THROWAWAY_KEY"):
        # Selftest only: a key made fresh each time, so the test can show that a
        # build signed with a different key carries a different certificate.
        tmp = Path(tempfile.mkdtemp(prefix="nora-throwaway-")) / "throwaway.p12"
        return _make_keystore(tmp, _keystore_pass())
    blob = (os.environ.get("NORA_KEYSTORE_B64") or "").strip()
    if blob:
        try:
            data = base64.b64decode(blob, validate=True)
        except Exception:  # noqa: BLE001
            raise ToolError("the signing key secret is not valid base64")
        KEYSTORE_PATH.parent.mkdir(parents=True, exist_ok=True)
        KEYSTORE_PATH.write_bytes(data)
        try:
            os.chmod(KEYSTORE_PATH, 0o600)
        except OSError:
            pass
        return str(KEYSTORE_PATH)
    if KEYSTORE_PATH.exists():
        return str(KEYSTORE_PATH)
    raise ToolError("this build cannot be signed: the signing key is missing from the job "
                    "(set the NORA_KEYSTORE_B64 secret)")


def _last_version_code(package):
    try:
        data = json.loads(VERSION_CODES.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    v = data.get(package)
    return int(v) if isinstance(v, (int, float)) else None


def _remember_version_code(package, code):
    try:
        VERSION_CODES.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(VERSION_CODES.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
        data[package] = int(code)
        VERSION_CODES.write_text(json.dumps(data), "utf-8")
    except OSError:
        pass


def _version_code(p, package):
    """The versionCode for this build, refused if the phone would not update.

    Android installs an update only when the versionCode is higher than the one
    already there, so a repeat or a step back is caught here rather than at the
    phone, where the only message is a refusal to install.
    """
    code = P.opt_num(p, "version_code", lo=1, hi=2100000000, integer=True)
    last = _last_version_code(package)
    if code is None:
        if last is not None:
            raise ToolError("this app was last built as version %d, so this build needs a version_code "
                            "higher than that or the phone will refuse the update" % last)
        raise ToolError("missing parameter: version_code. Android only installs an update with a "
                        "higher version code, so every build needs one")
    if last is not None and int(code) <= last:
        raise ToolError("version_code %d is not higher than %d, the last version built for %s, "
                        "so the phone would refuse the update" % (int(code), last, package))
    return int(code)


def _gradle_home(version=GRADLE_VERSION):
    """A pinned Gradle, downloaded once and cached between runs.

    The image's own Gradle is newer than the Android plugin this scaffold pins,
    and a project that arrives without a wrapper still has to be built with a
    version the plugin accepts. The cache lives where the workflow's model cache
    already looks, so the second run does not download it again.
    """
    binary = GRADLE_CACHE / ("gradle-%s" % version) / "bin" / "gradle"
    if binary.exists():
        return str(binary)
    GRADLE_CACHE.mkdir(parents=True, exist_ok=True)
    archive = GRADLE_CACHE / ("gradle-%s-bin.zip" % version)
    try:
        url = GRADLE_URL if version == GRADLE_VERSION else "https://services.gradle.org/distributions/gradle-%s-bin.zip" % version
        with urllib.request.urlopen(url, timeout=300) as r, open(archive, "wb") as f:
            shutil.copyfileobj(r, f)
        with zipfile.ZipFile(archive) as z:
            z.extractall(GRADLE_CACHE)
    except Exception as e:  # noqa: BLE001
        raise ToolError("could not fetch Gradle for this build: %s" % str(e)[:200])
    if not binary.exists():
        raise ToolError("Gradle unpacked but the binary is not where it should be")
    try:
        binary.chmod(0o755)
    except OSError:
        pass
    return str(binary)


def _gradle_command(root, version=None):
    wrapper = root / "gradlew"
    if wrapper.exists():
        try:
            wrapper.chmod(0o755)
        except OSError:
            pass
        return [str(wrapper)], "wrapper"
    return [_gradle_home(version or GRADLE_VERSION)], "downloaded"


TASK_FAILED = re.compile(r"^> Task (\S+) FAILED")
KOTLIN_ERR = re.compile(r"^e: ")
JAVA_ERR = re.compile(r"^error: ")


def _looks_like_app_code_error(log):
    """A compile error in the app's own source, rather than a tooling mismatch.

    Only the first kind should stop the fallback: retrying a missing import with
    an older toolchain would waste a build and say the same thing again.
    """
    for line in (log or "").splitlines():
        t = line.strip()
        if t.startswith("e: ") and (".kt" in t or ".java" in t):
            return True
        if t.startswith("error: ") and (".kt" in t or ".java" in t):
            return True
    return False


def _required_compile_sdk(log):
    """The compileSdk the downloaded libraries insist on, when they say so."""
    found = [int(m) for m in re.findall(r"compile against version (\d+)", log)]
    found += [int(m) for m in re.findall(r"compileSdkVersion = (\d+)", log)]
    found += [int(m) for m in re.findall(r"minCompileSdk[^0-9]{0,12}(\d+)", log)]
    found += [int(m) for m in re.findall(r"requires (?:a )?compileSdk[^0-9]{0,12}(\d+)", log, re.I)]
    return max(found) if found else None


def _attempts_message(attempts):
    """One sentence for the app: the last failure, plus the newer set's if it also failed."""
    if not attempts:
        return "the build did not run"
    message = attempts[-1]["error"]
    if len(attempts) > 1:
        return "%s (after a newer toolchain also failed: %s)" % (message, attempts[0]["error"])
    return message


def _failure_message(log, root=None, limit=500):
    """What the compiler said, in the fewest words that still tell him what to fix.

    The app shows this text unchanged, so a generic "build failed" would make
    the loop useless: he has to be able to tell a missing import from a broken
    manifest. Take the failing task and the compiler's own error lines.
    """
    lines = [l.rstrip() for l in (log or "").splitlines()]
    failed = []
    for line in lines:
        m = TASK_FAILED.match(line.strip())
        if m and m.group(1) not in failed:
            failed.append(m.group(1))
    errors = [l.strip() for l in lines if KOTLIN_ERR.match(l.strip()) or JAVA_ERR.match(l.strip())]
    if not errors:
        for i, line in enumerate(lines):
            if "What went wrong" in line:
                block = [l.strip() for l in lines[i + 1:i + 5] if l.strip() and not l.strip().startswith("Try:")]
                errors.extend(block)
                break
    if not errors:
        errors = [l.strip() for l in lines[-4:] if l.strip()]
    # Gradle's first line often only names the task; the cause underneath is
    # what actually tells him what to fix.
    if len(errors) < 2:
        for line in lines:
            if line.strip().startswith("Caused by:"):
                errors.append(line.strip())
                if len(errors) >= 2:
                    break
    task = (failed[-1].lstrip(":") if failed else "")
    msg = (task + " failed: " if task else "the build failed: ") + " | ".join(errors[:4])
    # The paths are the scaffold's own, and he never sees that layout: leave the
    # file name he knows and the line and column he can act on.
    msg = msg.replace("file://", "")
    if root is not None:
        msg = msg.replace(str(root) + "/", "")
    msg = re.sub(r"app/src/main/(?:java|kotlin)/\S*/", "", msg)
    msg = re.sub(r"\s+", " ", msg)
    # The app gets the short version; the job log keeps everything, because the
    # only place a toolchain failure can be diagnosed from is that log.
    print("FULL ERROR: " + msg, flush=True)
    if len(msg) > limit:
        msg = msg[:limit].rsplit(" ", 1)[0] + "..."
    return msg


@tool("android_build")
def android_build(p, inputs, outdir):
    """Build a debug APK from an Android app sent as a zip of its source."""
    if len(inputs) != 1:
        raise ToolError("android_build takes exactly one zip of the app")

    package = P.text(p, "package", "", 120).strip()
    if not package:
        raise ToolError("android_build needs a package name, for example com.example.app")
    if not PACKAGE_RE.match(package):
        raise ToolError("that package name is not valid; it needs at least two parts, like com.example.app")
    app_name = P.text(p, "app_name", package.split(".")[-1].capitalize(), 60).strip() or "App"
    min_sdk = int(P.num(p, "min_sdk", default=24, lo=21, hi=34, integer=True))
    target_sdk = int(P.num(p, "target_sdk", default=35, lo=24, hi=36, integer=True))
    if target_sdk < min_sdk:
        raise ToolError("target_sdk cannot be lower than min_sdk")
    mode = P.choice(p, "mode", ["debug", "release"], "debug")
    release = mode == "release"
    task = "assembleRelease" if release else "assembleDebug"

    src = Path(inputs[0]["path"])
    if not zipfile.is_zipfile(src):
        raise ToolError("that file is not a zip; send the app's folder as a zip")

    java = _java_home()
    if not java:
        raise ToolError("no JDK the Android build accepts is installed in this job")
    sdk = _sdk_root()
    if not sdk:
        raise ToolError("the Android SDK is not installed in this job")

    # Every path handed to Gradle must be absolute: Gradle runs with its working
    # directory inside the scaffolded project, so a relative one lands somewhere
    # that does not exist. media_job.py passes a relative outdir in a real job.
    outdir = Path(outdir).resolve()
    work = (outdir.parent / "android-work").resolve()
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    android_user_home = work / ".android"
    android_user_home.mkdir(parents=True, exist_ok=True)
    unpacked = work / "input"
    unpacked.mkdir(parents=True, exist_ok=True)
    _unzip(src, unpacked)
    tree = _strip_single_dir(unpacked)

    sources = [f for f in tree.rglob("*") if f.suffix in (".kt", ".java") and f.is_file()]
    if not sources:
        raise ToolError("that zip has no .kt or .java files, so there is nothing to build")
    replaced = sorted({p.name for p in tree.rglob("*") if p.is_file() and p.name in TEMPLATE_OWNED})
    activity = _launcher_activity(sources)

    env = dict(os.environ)
    env.update({
        "JAVA_HOME": java,
        "ANDROID_HOME": sdk,
        "ANDROID_SDK_ROOT": sdk,
        "GRADLE_USER_HOME": env.get("GRADLE_USER_HOME") or str(Path.home() / ".gradle"),
        "ANDROID_USER_HOME": str(android_user_home),
        "TERM": "dumb",
    })
    version_code = _version_code(p, package)
    env["NORA_KEYSTORE"] = _ensure_keystore()
    env["NORA_KEYSTORE_PASS"] = _keystore_pass()

    # The newest stable versions first, then the set last known to work. An
    # update that breaks the build falls back instead of failing the job, and
    # the result says which set was used. A mistake in the app's own code stops
    # here on the first try: retrying that with older tools would only waste a
    # build and say the same thing.
    attempts = []
    chosen = None
    compile_sdk = None
    last = len(toolchain.candidates())
    for i, tc in enumerate(toolchain.candidates()):
        # Each candidate starts from the app's own target: a compileSdk bumped
        # for one toolchain must not follow the build into the next one.
        compile_sdk = None
        root = _scaffold(tree, work, package, app_name, min_sdk, target_sdk, activity, release, tc,
                         compile_sdk, version_code)
        started = time.time()
        try:
            # Fetching Gradle is part of the attempt: a version that cannot be
            # downloaded is exactly the kind of breakage the fallback is for.
            gradle, gradle_from = _gradle_command(root, tc["gradle"])
        except ToolError as e:
            attempts.append({"toolchain": toolchain.describe(tc), "seconds": int(time.time() - started),
                             "error": str(e)})
            if i + 1 >= last:
                raise ToolError(_attempts_message(attempts))
            continue
        cmd = gradle + [task, "--no-daemon", "--console=plain",
                        "-Dorg.gradle.jvmargs=-Xmx3g -Dfile.encoding=UTF-8"]
        started = time.time()
        try:
            r = subprocess.run(cmd, cwd=str(root), env=env, capture_output=True, text=True, timeout=BUILD_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ToolError("the build ran past nineteen minutes and was stopped")
        except OSError as e:
            raise ToolError("could not start Gradle: %s" % str(e)[:200])
        log = (r.stdout or "") + "\n" + (r.stderr or "")
        # A library can demand a newer compileSdk than the app targets. That is
        # a one-line fix, so do it and build again rather than fall back to
        # older tools for a reason that has nothing to do with the app.
        platform_missing = None
        for _ in range(3):
            if r.returncode == 0:
                break
            need = _required_compile_sdk(log)
            if not need or need <= (compile_sdk or target_sdk):
                break
            compile_sdk = need
            if not _ensure_platform(sdk, need):
                # The libraries want an API this runner cannot install. That is a
                # reason to try the older toolchain, not to fail his build.
                platform_missing = ("the libraries need compileSdk %d, which this runner "
                                    "cannot install" % need)
                break
            root = _scaffold(tree, work, package, app_name, min_sdk, target_sdk, activity, release, tc,
                             compile_sdk, version_code)
            try:
                r = subprocess.run(cmd, cwd=str(root), env=env, capture_output=True, text=True, timeout=BUILD_TIMEOUT)
            except subprocess.TimeoutExpired:
                raise ToolError("the build ran past nineteen minutes and was stopped")
            except OSError as e:
                raise ToolError("could not start Gradle: %s" % str(e)[:200])
            log = (r.stdout or "") + "\n" + (r.stderr or "")
        took = int(time.time() - started)
        if platform_missing:
            attempts.append({"toolchain": toolchain.describe(tc), "seconds": took,
                             "error": platform_missing})
            if i + 1 >= last:
                raise ToolError(_attempts_message(attempts))
            continue
        if r.returncode == 0:
            chosen = {"tc": tc, "seconds": took, "gradle_from": gradle_from, "compile_sdk": compile_sdk or target_sdk,
                      "source": "newest" if i == 0 else "known-good"}
            break
        message = _failure_message(log, root)
        # Gradle's own tail goes to the job log: the summary keeps the short
        # sentence, but a failure nobody can diagnose is worse than a long log.
        print("BUILD LOG TAIL (%s):\n%s" % (toolchain.describe(tc), "\n".join(log.splitlines()[-40:])), flush=True)
        attempts.append({"toolchain": toolchain.describe(tc), "seconds": took, "error": message})
        if _looks_like_app_code_error(log) or i + 1 >= last:
            raise ToolError(_attempts_message(attempts))

    apks = [a for a in root.glob("**/build/outputs/apk/**/*.apk") if a.is_file()]
    if not apks:
        raise ToolError("the build finished but produced no APK")
    _remember_version_code(package, version_code)
    want = "release" if release else "debug"
    apks.sort(key=lambda a: (0 if want in a.name else 1, -a.stat().st_size))
    apk = apks[0]

    # An APK is a zip; if it opens and holds the two things every APK holds,
    # it is a real build output rather than something empty or truncated.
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
    return {"outputs": [{"path": out, "name": out.name,
                         "mime": "application/vnd.android.package-archive"}],
            "meta": {"package": package, "app_name": app_name, "min_sdk": min_sdk,
                     "target_sdk": target_sdk, "mode": mode,
                     "minified": bool(release), "shrunk": bool(release),
                     "signing": ("a key this runner generated for personal use, not a store key"
                                 if release else "debug key, installs on a phone"),
                     "scaffolded": True,
                     "toolchain": toolchain.describe(chosen["tc"]),
                     "toolchain_source": chosen["source"],
                     "toolchain_attempts": attempts,
                     "template_replaced": replaced, "launcher_activity": activity,
                     "gradle": chosen["gradle_from"], "compile_sdk": chosen["compile_sdk"],
                     "version_code": version_code, "signed": True,
                     "bytes": out.stat().st_size,
                     "build_seconds": chosen["seconds"], "dex_files": len(dexes),
                     "jdk": Path(java).name, "apk_from": str(apk.relative_to(root))}}
