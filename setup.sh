#!/usr/bin/env bash
# U1 Scan Studio setup (Linux): a private Python 3.10 environment in .venv (uv, no system Python needed), the
# packages, optionally the model-building packages (NVIDIA or AMD graphics card), and an application-menu entry.
#   ./setup.sh [--gpu auto|yes|no] [--no-shortcut]
# Run again any time: it only adds what is missing. Needs x86_64 and glibc 2.35+ (Ubuntu 22.04, Debian 12, Fedora 36).
set -euo pipefail
APP="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP"
GPU=auto; SHORTCUT=1
while [ $# -gt 0 ]; do
  case "$1" in
    --gpu) GPU="${2:-}"; shift 2 ;;
    --gpu=*) GPU="${1#*=}"; shift ;;
    --no-shortcut) SHORTCUT=0; shift ;;
    -h|--help) sed -n 2,5p "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (see --help)"; exit 2 ;;
  esac
done
case "$GPU" in auto|yes|no) ;; *) echo "--gpu takes auto, yes or no"; exit 2 ;; esac
mkdir -p .tools
exec > >(tee -a .tools/setup.log) 2>&1
trap 'echo; echo "Setup failed. Log: $APP/.tools/setup.log"' ERR
step() { printf '\n== %s\n' "$1"; }

[ "$(uname -m)" = x86_64 ] || { echo "U1 Scan Studio needs an x86_64 PC (this is $(uname -m))."; exit 1; }

# 1. uv (a small Python installer, kept inside the app folder)
UV="$APP/.tools/uv/uv"
if [ ! -x "$UV" ]; then
  step "Downloading uv"
  mkdir -p .tools/uv
  url="https://github.com/astral-sh/uv/releases/download/0.13.9/uv-x86_64-unknown-linux-gnu.tar.gz"
  if command -v curl >/dev/null 2>&1; then curl -fsSL "$url"; else wget -qO- "$url"; fi | tar -xz -C .tools/uv --strip-components=1
fi
export UV_PYTHON_INSTALL_DIR="$APP/.tools/python" UV_CACHE_DIR="$APP/.tools/cache"

# 2. Python 3.10 + packages
PY="$APP/.venv/bin/python"
if [ ! -x "$PY" ]; then step "Python 3.10"; "$UV" venv .venv --python 3.10 --managed-python; fi
step "Packages"
"$UV" pip install --python "$PY" -r requirements.txt

# 3. the window (Qt WebEngine) needs a few system libraries: name the missing ones
step "Checking system libraries"
QT="$("$PY" -c 'import os, PyQt6; print(os.path.join(os.path.dirname(PyQt6.__file__), "Qt6"))')"
missing="$( { ldd "$QT/plugins/platforms/libqxcb.so" "$QT/lib/libQt6WebEngineCore.so.6" 2>/dev/null || true; } | awk '/not found/ {print $1}' | sort -u | tr '\n' ' ')"
if [ -n "$missing" ]; then
  echo "Missing system libraries for the app window: $missing"
  echo "Ubuntu / Debian:  sudo apt install libnss3 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 libegl1 libasound2 libxcomposite1 libxdamage1 libxrandr2 libxtst6"
  FPK="nss libxkbcommon-x11 xcb-util-cursor xcb-util-wm xcb-util-keysyms libglvnd-egl alsa-lib libXcomposite libXdamage libXrandr libXtst"
  if [ -e /run/ostree-booted ]; then   # Fedora Atomic (Silverblue, Kinoite): no dnf on the host
    echo "Fedora Silverblue / Kinoite:  sudo rpm-ostree install $FPK   (then restart the PC)"
  else
    echo "Fedora:           sudo dnf install $FPK"
  fi
  echo "Then start U1 Scan Studio (no need to run setup again)."
else
  echo "ok"
fi

# 4. model building: an NVIDIA graphics card (CUDA), else an AMD one with >= 4 GB of its own VRAM (ROCm; an iGPU
#    reports only its small carve-out, so it does not count)
has_nvidia=0; command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1 && has_nvidia=1
has_amd=0
if [ -e /dev/kfd ]; then
  for f in /sys/class/drm/card*/device/mem_info_vram_total; do
    if [ "$(cat "${f%/*}/vendor" 2>/dev/null)" = 0x1002 ] && [ "$(cat "$f" 2>/dev/null || echo 0)" -ge $((4 << 30)) ]; then has_amd=1; fi
  done
fi
GPU_REQ=""
if [ $has_nvidia = 1 ]; then GPU_REQ=requirements-gpu.txt; GPU_WHAT="PyTorch with CUDA, about 3 GB"
elif [ $has_amd = 1 ]; then GPU_REQ=requirements-gpu-rocm.txt; GPU_WHAT="PyTorch with ROCm, about 17 GB"
fi
if [ "$GPU" = auto ]; then GPU=$([ -n "$GPU_REQ" ] && echo yes || echo no); fi
if [ "$GPU" = yes ] && [ -z "$GPU_REQ" ]; then
  echo "No NVIDIA driver (nvidia-smi), and no AMD graphics card with 4 GB or more (/dev/kfd): skipping model building. Scans can be exported and built on another PC."; GPU=no
fi
if [ "$GPU" = yes ]; then
  step "Model building ($GPU_WHAT)"
  if [ "$GPU_REQ" = requirements-gpu-rocm.txt ] && ! { [ -r /dev/kfd ] && [ -w /dev/kfd ]; }; then
    echo "No access to /dev/kfd: add yourself to its group (sudo usermod -aG render,video \$USER), then log in again."
  fi
  "$UV" pip install --python "$PY" --index-strategy unsafe-best-match -r "$GPU_REQ"
  "$PY" -c "import torch; ok = torch.cuda.is_available(); print('ROCm:' if torch.version.hip else 'CUDA:', ok, torch.cuda.get_device_name(0) if ok else '')"
else
  echo "Model building not installed: this PC scans; export scans to build them on a PC with an NVIDIA card (or an AMD one on Linux)."
fi

# 5. application menu entry
chmod +x "$APP/u1-scan-studio" "$APP/setup.sh" 2>/dev/null || true
if [ $SHORTCUT = 1 ]; then
  step "Application menu"
  dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"; mkdir -p "$dir"
  cat > "$dir/u1-scan-studio.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=U1 Scan Studio
Comment=3D scanning with the Snapmaker U1 camera and a turntable
Exec="$APP/u1-scan-studio"
Icon=$APP/app/icon.png
Terminal=false
Categories=Graphics;3DGraphics;
EOF
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$dir" >/dev/null 2>&1 || true
  echo "added: $dir/u1-scan-studio.desktop"
fi
step "Done. Start U1 Scan Studio from the application menu, or run: $APP/u1-scan-studio"
