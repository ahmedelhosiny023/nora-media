#!/usr/bin/env bash
# Install only what the tool in this job needs, so a video cut does not wait
# for torch. Called by .github/workflows/media.yml.
set -euo pipefail
tool="${1:-}"
PIP="python -m pip install --disable-pip-version-check --no-input"

# ffmpeg is not on every runner image, and nearly every media tool needs it
# (and ffprobe, which comes with it). Check rather than assume.
if ! command -v ffmpeg >/dev/null 2>&1; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq --no-install-recommends ffmpeg
fi
case "$tool" in
  image_cutout)
    $PIP -r runner/requirements-image.txt
    ;;
  image_upscale)
    # torch and torchvision must come from the same build: spandrel imports
    # torchvision, and a mismatched pair fails at import.
    $PIP torch==2.5.1 torchvision==0.20.1 --index-url https://download.pytorch.org/whl/cpu
    $PIP -r runner/requirements-upscale.txt
    ;;
  audio_transcribe|video_burn_subtitles)
    $PIP -r runner/requirements-asr.txt
    ;;
  pdf_from_text|image_to_pdf|pdf_to_word)
    sudo apt-get update -qq
    sudo apt-get install -y -qq --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libcairo2
    $PIP -r runner/requirements-docs.txt
    ;;
  pdf_merge)
    # Merging needs only pypdf. The rest of the document set is about a hundred
    # megabytes of weasyprint, pdf2docx and PyMuPDF that a merge never touches.
    $PIP pypdf==5.1.0
    ;;
  android_build)
    # Nothing to install: the runner image carries JDK 17 and the Android SDK at
    # /usr/local/lib/android/sdk, and the tool finds both itself. Fail loudly if
    # a future image drops them, rather than failing later inside Gradle.
    test -d /usr/local/lib/android/sdk || { echo "no Android SDK on this runner image" >&2; exit 1; }
    java -version
    ;;
  android_screenshots)
    test -d /usr/local/lib/android/sdk || { echo "no Android SDK on this runner image" >&2; exit 1; }
    java -version
    ;;
  video_motion)
    # HyperFrames needs Node 22 (the image ships 20) and a headless Chrome. Both
    # go under the cached folder so only the first job pays for them.
    CACHE="$HOME/.cache/nora-media"
    NODE="$CACHE/node22"
    if [ ! -x "$NODE/bin/node" ]; then
      V=22.20.0
      mkdir -p "$NODE"
      curl -fsSL --retry 3 -o /tmp/node22.tar.xz \
        "https://nodejs.org/dist/v$V/node-v$V-linux-x64.tar.xz"
      tar -xJf /tmp/node22.tar.xz -C "$NODE" --strip-components=1
      rm -f /tmp/node22.tar.xz
    fi
    export PATH="$NODE/bin:$PATH"
    node --version
    HF="$CACHE/hyperframes"
    if [ ! -x "$HF/node_modules/.bin/hyperframes" ]; then
      mkdir -p "$HF"
      ( cd "$HF" && npm init -y >/dev/null 2>&1 && npm install --no-audit --no-fund hyperframes@0.10.80 )
    fi
    "$HF/node_modules/.bin/hyperframes" browser ensure
    ;;
  tool_install)
    # git, a virtualenv and a network namespace to run the sample in. All three
    # are on the image already; installing nothing is the correct answer here.
    git --version
    python3 -m venv --help >/dev/null
    unshare --version
    ;;
  sheet_write|sheet_edit|sheet_read)
    # openpyxl is pure Python and small; no LibreOffice needed for .xlsx itself.
    $PIP openpyxl==3.1.5
    ;;
  word_to_pdf)
    sudo apt-get update -qq
    sudo apt-get install -y -qq --no-install-recommends libreoffice-writer fonts-dejavu-core
    $PIP -r runner/requirements-docs.txt
    ;;
  rife_interpolate)
    sudo apt-get update -qq
    sudo apt-get install -y -qq --no-install-recommends unzip libvulkan1 mesa-vulkan-drivers
    mkdir -p "$HOME/.cache/nora-media/rife"
    if [ ! -d "$HOME/.cache/nora-media/rife/rife-ncnn-vulkan-20221029-ubuntu" ]; then
      curl -sL --retry 3 -o /tmp/rife.zip \
        https://github.com/nihui/rife-ncnn-vulkan/releases/download/20221029/rife-ncnn-vulkan-20221029-ubuntu.zip
      unzip -q -o /tmp/rife.zip -d "$HOME/.cache/nora-media/rife"
    fi
    chmod +x "$HOME/.cache/nora-media/rife"/rife-ncnn-vulkan-*/rife-ncnn-vulkan
    ;;
  auto_editor)
    $PIP auto-editor==29.3.1
    ;;
  site_screenshot)
    $PIP -r runner/requirements-web.txt
    python -m playwright install --with-deps chromium
    ;;
  *)
    echo "no python packages needed for $tool (ffmpeg only)"
    ;;
esac
python -c "import sys; print('python', sys.version.split()[0])"
