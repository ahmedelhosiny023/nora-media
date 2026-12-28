"""Android screenshots: draw the app's screen off-device and return PNGs.

Two kinds of app, two ways of drawing, both on the JVM so a screenshot costs
seconds instead of an emulator boot:

  composable  Paparazzi renders the composable through layoutlib.
  activity    The activity is launched with Robolectric in its native graphics
              mode, which draws with the same layoutlib-backed renderer, and
              the window's view tree is drawn onto a bitmap and written as PNG.

What either draws is the layout the app lays out; device-only things - the
system status bar, real device fonts, animations, anything that needs a
running phone - are not in the picture, and the result says so.

The build for a screenshot job is pinned to the Android plugin and Gradle
versions Paparazzi supports, which are older than the ones a plain build uses.
"""
import re
import shutil
import subprocess
import time
from pathlib import Path

import params as P
from registry import ToolError, tool

import android_ops as A

PAPARAZZI = "1.3.5"
ROBOLECTRIC = "4.14.1"
ANDROIDX_TEST_CORE = "1.6.1"
ANDROIDX_TEST_EXT = "1.2.1"
SCREENSHOT_AGP = "8.5.2"
SCREENSHOT_KOTLIN = "2.0.21"
SCREENSHOT_GRADLE = "8.7"
BUILD_TIMEOUT = 900
MAX_SHOTS = 4
COMPOSABLE_RE = re.compile(r"@Composable\s+(?:private\s+|internal\s+)?fun\s+(\w+)\s*\(\s*\)")


def _screenshot_app_build(package, min_sdk, target_sdk, composable, mode="composable"):
    extra_plugin = '    id("app.cash.paparazzi")\n' if mode == "composable" else ""
    if mode == "composable":
        test_block = ""
        test_deps = ""
    else:
        # A unit test that launches an activity needs the app's resources and
        # manifest, so the binary-resource flag has to be on.
        test_block = """
    testOptions {
        unitTests {
            isIncludeAndroidResources = true
            isReturnDefaultValues = true
        }
    }
"""
        test_deps = """
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.robolectric:robolectric:%s")
    testImplementation("androidx.test:core:%s")
    testImplementation("androidx.test.ext:junit:%s")
""" % (ROBOLECTRIC, ANDROIDX_TEST_CORE, ANDROIDX_TEST_EXT)
    plugins_block = """plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
""" + extra_plugin + """}

"""
    body = """
android {
    namespace = "%(package)s"
    compileSdk = %(compile_sdk)d

    defaultConfig {
        applicationId = "%(package)s"
        minSdk = %(min_sdk)d
        targetSdk = %(target_sdk)d
        versionCode = 1
        versionName = "1.0"
    }

    buildTypes {
        release { isMinifyEnabled = false }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions { jvmTarget = "17" }
    buildFeatures { compose = true }
%(test_block)s}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation(platform("androidx.compose:compose-bom:%(bom)s"))
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.material3:material3")
%(test_deps)s}
""" % {"package": package, "compile_sdk": target_sdk, "min_sdk": min_sdk,
       "target_sdk": target_sdk, "test_block": test_block, "bom": A.COMPOSE_BOM,
       "test_deps": test_deps}
    return plugins_block + body


def _screenshot_root_build(mode="composable"):
    paparazzi = ('    id("app.cash.paparazzi") version "%s" apply false\n' % PAPARAZZI
                 if mode == "composable" else "")
    return """plugins {
    id("com.android.application") version "%s" apply false
    id("org.jetbrains.kotlin.android") version "%s" apply false
    id("org.jetbrains.kotlin.plugin.compose") version "%s" apply false
%s}
""" % (SCREENSHOT_AGP, SCREENSHOT_KOTLIN, SCREENSHOT_KOTLIN, paparazzi)


def _screenshot_test(package, composable):
    return """package %s

import app.cash.paparazzi.DeviceConfig
import app.cash.paparazzi.Paparazzi
import org.junit.Rule
import org.junit.Test

class NoraScreenshotTest {
    @get:Rule
    val paparazzi = Paparazzi(deviceConfig = DeviceConfig.PIXEL_5)

    @Test
    fun home() {
        paparazzi.snapshot { %s() }
    }
}
""" % (package, composable)


ACTIVITY_SCREEN_TEST = '''package %s

import android.graphics.Bitmap
import android.graphics.Canvas
import android.view.View
import androidx.test.core.app.ActivityScenario
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowLooper
import java.io.File
import java.io.FileOutputStream

// Draws the app's real activity, off a real device. Robolectric runs the
// activity lifecycle and, in its native graphics mode, paints with the same
// layoutlib renderer Paparazzi uses, so the pixels are the screen the app
// lays out rather than a placeholder.
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [%d], qualifiers = "w%ddp-h%ddp-xhdpi")
class NoraActivityScreenshotTest {
    @Test
    fun screen() {
        ActivityScenario.launch(%s::class.java).use { scenario ->
            scenario.onActivity { activity ->
                ShadowLooper.shadowMainLooper().idle()
                val view: View = activity.window.decorView
                if (view.width <= 0 || view.height <= 0) {
                    val w = (%d * activity.resources.displayMetrics.density).toInt()
                    val h = (%d * activity.resources.displayMetrics.density).toInt()
                    view.measure(
                        View.MeasureSpec.makeMeasureSpec(w, View.MeasureSpec.EXACTLY),
                        View.MeasureSpec.makeMeasureSpec(h, View.MeasureSpec.EXACTLY))
                    view.layout(0, 0, w, h)
                }
                val bitmap = Bitmap.createBitmap(
                    maxOf(view.width, 1), maxOf(view.height, 1), Bitmap.Config.ARGB_8888)
                view.draw(Canvas(bitmap))
                val dir = File("build/nora-shots")
                dir.mkdirs()
                FileOutputStream(File(dir, "screen-1.png")).use {
                    bitmap.compress(Bitmap.CompressFormat.PNG, 100, it)
                }
            }
        }
    }
}
'''

SCREEN_W_DP = 393
SCREEN_H_DP = 851
SCREEN_SDK = 34


def _activity_class_name(package, activity):
    """The launcher activity as a fully qualified class name."""
    if activity.startswith("."):
        return package + activity
    if "." in activity:
        return activity
    return package + "." + activity


ACTIVITY_CLASS = re.compile(r"class\s+\w+\s*:\s*(?:ComponentActivity|AppCompatActivity|Activity)\b")


def _has_activity(sources):
    for f in sources:
        if ACTIVITY_CLASS.search(f.read_text("utf-8", errors="replace")):
            return True
    return False


def _find_composable(sources, wanted):
    """The composable to draw: the one named, or the first one that takes nothing."""
    if wanted:
        pattern = re.compile(r"@Composable\s+(?:private\s+|internal\s+)?fun\s+" + re.escape(wanted) + r"\s*\(")
        for f in sources:
            if pattern.search(f.read_text("utf-8", errors="replace")):
                return wanted
        raise ToolError("this project has no composable called %s" % wanted)
    for f in sources:
        m = COMPOSABLE_RE.search(f.read_text("utf-8", errors="replace"))
        if m:
            return m.group(1)
    return None


@tool("android_screenshots")
def android_screenshots(p, inputs, outdir):
    """Draw the app's Compose screen off-device and return PNG images."""
    if len(inputs) != 1:
        raise ToolError("android_screenshots takes exactly one zip of the app")

    package = P.text(p, "package", "", 120).strip()
    if not package:
        raise ToolError("android_screenshots needs a package name, for example com.example.app")
    if not A.PACKAGE_RE.match(package):
        raise ToolError("that package name is not valid; it needs at least two parts, like com.example.app")
    app_name = P.text(p, "app_name", package.split(".")[-1].capitalize(), 60).strip() or "App"
    min_sdk = int(P.num(p, "min_sdk", default=24, lo=21, hi=34, integer=True))
    target_sdk = int(P.num(p, "target_sdk", default=35, lo=24, hi=36, integer=True))
    wanted = P.text(p, "composable", "", 80).strip()

    src = Path(inputs[0]["path"])
    if not A.zipfile.is_zipfile(src):
        raise ToolError("that file is not a zip; send the app's folder as a zip")

    java = A._java_home()
    if not java:
        raise ToolError("no JDK the Android build accepts is installed in this job")
    sdk = A._sdk_root()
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
    A._unzip(src, unpacked)
    tree = A._strip_single_dir(unpacked)

    sources = [f for f in tree.rglob("*") if f.suffix == ".kt" and f.is_file()]
    if not sources:
        raise ToolError("that zip has no .kt files, so there is nothing to draw")
    composable = _find_composable(sources, wanted)
    activity = A._launcher_activity(sources)
    mode = "composable"
    activity_class = ""
    if not composable:
        # An app that draws in an activity is drawn by launching that activity
        # under Robolectric instead of rendering a composable through Paparazzi.
        if activity != ".MainActivity" or _has_activity(sources):
            mode = "activity"
            activity_class = _activity_class_name(package, activity)
        else:
            raise ToolError("no composable that takes no arguments was found in this app; "
                            "name one with the composable parameter")
    root = work / "project"
    main_dir = root / "app" / "src" / "main"
    main_dir.mkdir(parents=True, exist_ok=True)
    (root / "settings.gradle.kts").write_text(A._settings_kts(), "utf-8")
    (root / "build.gradle.kts").write_text(_screenshot_root_build(mode), "utf-8")
    (root / "gradle.properties").write_text(
        "org.gradle.jvmargs=-Xmx3g -Dfile.encoding=UTF-8\n"
        "android.useAndroidX=true\n"
        "kotlin.code.style=official\n", "utf-8")
    (root / "app" / "build.gradle.kts").write_text(
        _screenshot_app_build(package, min_sdk, target_sdk, composable, mode), "utf-8")
    A._place_app(tree, main_dir, package)
    if not (main_dir / "AndroidManifest.xml").exists():
        (main_dir / "AndroidManifest.xml").write_text(A._manifest_xml(package, app_name, activity), "utf-8")

    test_dir = root / "app" / "src" / "test" / "java" / Path(*package.split("."))
    test_dir.mkdir(parents=True, exist_ok=True)
    if mode == "composable":
        (test_dir / "NoraScreenshotTest.kt").write_text(_screenshot_test(package, composable), "utf-8")
        task = ["recordPaparazziDebug"]
    else:
        (test_dir / "NoraActivityScreenshotTest.kt").write_text(
            ACTIVITY_SCREEN_TEST % (package, SCREEN_SDK, SCREEN_W_DP, SCREEN_H_DP, activity_class,
                                    SCREEN_W_DP, SCREEN_H_DP), "utf-8")
        task = ["testDebugUnitTest", "--tests", "*NoraActivityScreenshotTest*"]

    gradle = A._gradle_home(SCREENSHOT_GRADLE)
    env = dict(A.os.environ)
    env.update({
        "JAVA_HOME": java,
        "ANDROID_HOME": sdk,
        "ANDROID_SDK_ROOT": sdk,
        "GRADLE_USER_HOME": env.get("GRADLE_USER_HOME") or str(Path.home() / ".gradle"),
        "ANDROID_USER_HOME": str(android_user_home),
        "TERM": "dumb",
    })
    cmd = [gradle] + task + ["--no-daemon", "--console=plain",
           "-Dorg.gradle.jvmargs=-Xmx3g -Dfile.encoding=UTF-8"]
    started = time.time()
    try:
        r = subprocess.run(cmd, cwd=str(root), env=env, capture_output=True, text=True, timeout=BUILD_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ToolError("the screenshot build ran past fifteen minutes and was stopped")
    took = int(time.time() - started)
    log = (r.stdout or "") + "\n" + (r.stderr or "")
    if r.returncode != 0:
        raise ToolError(A._failure_message(log, root))

    if mode == "composable":
        shots = sorted(root.glob("**/snapshots/images/*.png")) or sorted(root.glob("**/*.png"))
    else:
        shots = sorted(root.glob("**/nora-shots/*.png"))
    if not shots:
        raise ToolError("the render finished but wrote no image")
    outputs = []
    for i, shot in enumerate(shots[:MAX_SHOTS]):
        out = outdir / ("screen-%d-%s.png" % (i + 1, time.strftime("%Y%m%d-%H%M%S")))
        shutil.copyfile(shot, out)
        outputs.append({"path": out, "name": out.name, "mime": "image/png"})
    return {"outputs": outputs,
            "meta": {"composable": composable or None, "activity": activity_class or None,
                     "mode": mode, "screens": len(outputs),
                     "build_seconds": took, "device": "Pixel 5, 393x851 dp",
                     "note": ("drawn off-device with layoutlib: the layout the app lays out, "
                              "without a device. Device-only things - the system status bar, "
                              "real device fonts, animations, anything needing a running phone - "
                              "are not in the picture."),
                     "jdk": Path(java).name}}
