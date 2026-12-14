#!/usr/bin/env bash
set -euo pipefail

###############################################################################
# MakiMate + MicroMate Master Installation Script
# Target: Raspberry Pi 5 running Ubuntu 24.04 LTS (noble, aarch64) + ROS 2 Jazzy
# Location: scripts/install.sh
# Idempotent: Safe to re-run; skips already-built/installed components.
###############################################################################

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_HOME="$HOME"
SRC_BUILD_DIR="$USER_HOME"
ASR_VENV="$USER_HOME/asr_venv"
BLE_VENV="$USER_HOME/ble_env"
VOSK_DIR="$USER_HOME/vosk_models"

# Pinned tested revisions from working Pi 5 deployment
LIBPISP_REPO="https://github.com/raspberrypi/libpisp.git"
LIBPISP_REV="f8a5eb2"

LIBCAMERA_REPO="https://github.com/raspberrypi/libcamera.git"
LIBCAMERA_REV="c682979b"

RPICAM_REPO="https://github.com/raspberrypi/rpicam-apps.git"
RPICAM_REV="6800f96"

DXL_REPO="https://github.com/ROBOTIS-GIT/DynamixelSDK.git"
DXL_REV="54cabbf"

PIPER_VOICE_BASE_URL="https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/john/medium"
VOSK_MODEL_NAME="vosk-model-small-en-us-0.15"
VOSK_MODEL_URL="https://alphacephei.com/vosk/models/${VOSK_MODEL_NAME}.zip"

echo "=================================================================="
echo " MakiMate Full System Installer"
echo " Repo: $REPO_DIR"
echo " Arch: $(uname -m) | OS: $(lsb_release -ds 2>/dev/null || echo Ubuntu)"
echo "=================================================================="

# -----------------------------------------------------------------------------
# 1. System APT Repositories & Base Packages
# -----------------------------------------------------------------------------
echo "[1/9] Installing system APT packages (compilers, audio, vision, BT, ROS)..."
sudo apt-get update

sudo apt-get install -y \
  build-essential cmake meson ninja-build pkg-config git curl wget unzip zip \
  tmux vim htop tree ripgrep ca-certificates gnupg lsb-release software-properties-common \
  python3-dev python3-pip python3-venv python3-setuptools python3-wheel \
  python3-yaml python3-jinja2 python3-ply python3-serial python3-numpy \
  python3-scipy python3-pil python3-requests python3-opencv python3-lgpio python3-gpiozero \
  libopencv-dev v4l-utils i2c-tools usbutils \
  portaudio19-dev libportaudio2 libasound2-dev alsa-utils \
  pulseaudio pulseaudio-utils pipewire pipewire-pulse wireplumber libspa-0.2-bluetooth \
  espeak-ng ffmpeg sox pavucontrol \
  bluez bluez-tools libbluetooth-dev \
  libboost-dev libboost-program-options-dev libgnutls28-dev openssl libtiff5-dev \
  pybind11-dev libglib2.0-dev libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
  libdrm-dev libexif-dev libjpeg-dev libpng-dev libepoxy-dev nlohmann-json3-dev

# Install Docker CE if not already installed
if ! command -v docker >/dev/null 2>&1; then
  echo "  -> Installing Docker Engine & Compose plugin..."
  sudo install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  sudo chmod a+r /etc/apt/keyrings/docker.gpg
  echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
    $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
    sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
  sudo apt-get update
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
else
  echo "  -> Docker already installed."
fi

# Install ROS 2 Jazzy if not already installed
if [[ ! -f /opt/ros/jazzy/setup.bash ]]; then
  echo "  -> Adding ROS 2 Jazzy apt repository..."
  sudo curl -sSL https://raw.githubusercontent.com/ros/rosdistro/master/ros.key -o /usr/share/keyrings/ros-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/ros-archive-keyring.gpg] http://packages.ros.org/ros2/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") main" | \
    sudo tee /etc/apt/sources.list.d/ros2.list > /dev/null
  sudo apt-get update
fi

sudo apt-get install -y \
  ros-jazzy-desktop \
  ros-jazzy-dynamixel-sdk \
  ros-jazzy-camera-info-manager \
  ros-jazzy-image-tools \
  ros-jazzy-image-view \
  ros-jazzy-rqt \
  ros-jazzy-rqt-image-view \
  ros-jazzy-cv-bridge \
  python3-rosdep \
  python3-colcon-common-extensions \
  python3-colcon-meson

# -----------------------------------------------------------------------------
# 2. Hardware Permissions & ReSpeaker Udev Rules
# -----------------------------------------------------------------------------
echo "[2/9] Configuring hardware groups and udev rules..."
for grp in dialout video audio plugdev gpio i2c docker bluetooth; do
  if getent group "$grp" >/dev/null 2>&1; then
    sudo usermod -aG "$grp" "$USER" || true
  fi
done

if [[ -f "$REPO_DIR/scripts/install_respeaker_udev.sh" ]]; then
  bash "$REPO_DIR/scripts/install_respeaker_udev.sh"
else
  RULE_FILE="/etc/udev/rules.d/50-respeaker.rules"
  if [[ ! -f "$RULE_FILE" ]]; then
    echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="2886", ATTR{idProduct}=="0018", MODE:="0666"' | sudo tee "$RULE_FILE" > /dev/null
    sudo udevadm control --reload-rules
    sudo udevadm trigger
  fi
fi

# -----------------------------------------------------------------------------
# 3. Source Build: libpisp -> libcamera -> rpicam-apps (Pi 5 Camera Stack)
# -----------------------------------------------------------------------------
echo "[3/9] Building Raspberry Pi camera stack (libpisp, libcamera, rpicam-apps)..."
build_meson_repo() {
  local name="$1"
  local url="$2"
  local rev="$3"
  local meson_args="$4"
  local dir="$SRC_BUILD_DIR/$name"

  if [[ ! -d "$dir/.git" ]]; then
    echo "  -> Cloning $name..."
    git clone "$url" "$dir"
  fi

  git -C "$dir" fetch --all --tags || true
  git -C "$dir" checkout "$rev" || true

  if [[ ! -d "$dir/build" ]] || [[ "${FORCE_REBUILD:-0}" == "1" ]]; then
    echo "  -> Configuring and compiling $name..."
    rm -rf "$dir/build"
    # shellcheck disable=SC2086
    meson setup "$dir/build" "$dir" $meson_args
    ninja -C "$dir/build" -j"$(nproc)"
    sudo ninja -C "$dir/build" install
    sudo ldconfig
  else
    echo "  -> $name already built at $dir/build (set FORCE_REBUILD=1 to recompile)."
  fi
}

build_meson_repo "libpisp" "$LIBPISP_REPO" "$LIBPISP_REV" "--prefix=/usr/local"
build_meson_repo "libcamera" "$LIBCAMERA_REPO" "$LIBCAMERA_REV" \
  "--prefix=/usr/local -Dpipelines=rpi/vc4,rpi/pisp -Dipas=rpi/vc4,rpi/pisp -Dv4l2=true -Dgstreamer=enabled -Dtest=false -Dlc-compliance=disabled -Dcam=disabled -Dqcam=disabled -Ddocumentation=disabled -Dpycamera=enabled"
build_meson_repo "rpicam-apps" "$RPICAM_REPO" "$RPICAM_REV" \
  "--prefix=/usr/local -Denable_libav=disabled -Denable_drm=enabled -Denable_egl=disabled -Denable_qt=disabled -Denable_opencv=enabled -Denable_tflite=disabled -Denable_hailo=disabled"

# -----------------------------------------------------------------------------
# 4. Source Build: DynamixelSDK C++ Library + Python Motor SDK
# -----------------------------------------------------------------------------
echo "[4/9] Building DynamixelSDK C++ library and Python packages..."
DXL_DIR="$SRC_BUILD_DIR/DynamixelSDK"
if [[ ! -d "$DXL_DIR/.git" ]]; then
  git clone "$DXL_REPO" "$DXL_DIR"
fi
git -C "$DXL_DIR" checkout "$DXL_REV" || true

if [[ ! -f /usr/local/lib/libdxl_x64_cpp.so ]] || [[ "${FORCE_REBUILD:-0}" == "1" ]]; then
  make -C "$DXL_DIR/c++/build/linux64" -j"$(nproc)"
  sudo make -C "$DXL_DIR/c++/build/linux64" install
  sudo ldconfig
else
  echo "  -> libdxl_x64_cpp.so already installed in /usr/local/lib."
fi

# -----------------------------------------------------------------------------
# 5. ReSpeaker 4-Mic Array Drivers & Pixel Ring Library
# -----------------------------------------------------------------------------
echo "[5/9] Setting up ReSpeaker 4-Mic Array drivers & pixel_ring..."
if [[ ! -d "$SRC_BUILD_DIR/usb_4_mic_array" ]]; then
  git clone https://github.com/respeaker/usb_4_mic_array.git "$SRC_BUILD_DIR/usb_4_mic_array" || true
fi
if [[ ! -d "$SRC_BUILD_DIR/pixel_ring" ]]; then
  git clone https://github.com/respeaker/pixel_ring.git "$SRC_BUILD_DIR/pixel_ring" || true
fi

# -----------------------------------------------------------------------------
# 6. Piper TTS Binaries & Voice Models (en_US-john-medium)
# -----------------------------------------------------------------------------
echo "[6/9] Installing Piper TTS binary and voice models..."
mkdir -p "$REPO_DIR/piper_bin" "$REPO_DIR/piper_models"

if [[ -f "$REPO_DIR/piper_bin/install_piper.py" ]]; then
  python3 "$REPO_DIR/piper_bin/install_piper.py" || true
fi

if [[ ! -x "$REPO_DIR/piper_bin/piper/piper" ]]; then
  if [[ ! -f "$REPO_DIR/piper_bin/piper_linux_aarch64.tar.gz" ]]; then
    wget -O "$REPO_DIR/piper_bin/piper_linux_aarch64.tar.gz" \
      "https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_aarch64.tar.gz"
  fi
  tar -xzf "$REPO_DIR/piper_bin/piper_linux_aarch64.tar.gz" -C "$REPO_DIR/piper_bin/"
fi

if [[ ! -f "$REPO_DIR/piper_models/en_US-john-medium.onnx" ]]; then
  wget -O "$REPO_DIR/piper_models/en_US-john-medium.onnx" \
    "$PIPER_VOICE_BASE_URL/en_US-john-medium.onnx?download=true"
fi
if [[ ! -f "$REPO_DIR/piper_models/en_US-john-medium.onnx.json" ]]; then
  wget -O "$REPO_DIR/piper_models/en_US-john-medium.onnx.json" \
    "$PIPER_VOICE_BASE_URL/en_US-john-medium.onnx.json?download=true"
fi

# -----------------------------------------------------------------------------
# 7. Vosk Offline ASR Models
# -----------------------------------------------------------------------------
echo "[7/9] Ensuring Vosk speech recognition model is present..."
mkdir -p "$VOSK_DIR"
if [[ ! -d "$VOSK_DIR/$VOSK_MODEL_NAME" ]]; then
  wget -O "/tmp/${VOSK_MODEL_NAME}.zip" "$VOSK_MODEL_URL"
  unzip -q "/tmp/${VOSK_MODEL_NAME}.zip" -d "$VOSK_DIR/"
  rm -f "/tmp/${VOSK_MODEL_NAME}.zip"
else
  echo "  -> Vosk model already present at $VOSK_DIR/$VOSK_MODEL_NAME."
fi

# -----------------------------------------------------------------------------
# 8. Python Environments (System, ~/asr_venv, ~/ble_env)
# -----------------------------------------------------------------------------
echo "[8/9] Installing Python dependencies across System, asr_venv, and ble_env..."

# System Python packages (--break-system-packages required on Ubuntu 24.04)
pip3 install --break-system-packages --upgrade \
  "numpy<2.0" \
  pyserial==3.5 \
  dynamixel-sdk==4.1.0 \
  dynamixel-easy-sdk==4.1.0 \
  piper-tts \
  onnxruntime \
  sounddevice \
  vosk==0.3.45 \
  spidev \
  websockets \
  tqdm

# ASR / ROS 2 Python Virtual Environment (inherits system ROS 2 Jazzy packages)
if [[ ! -d "$ASR_VENV" ]]; then
  python3 -m venv --system-site-packages "$ASR_VENV"
fi
"$ASR_VENV/bin/pip" install --upgrade pip
"$ASR_VENV/bin/pip" install \
  dynamixel-sdk==4.1.0 \
  dynamixel-easy-sdk==4.1.0 \
  pyusb==1.3.1 \
  pyttsx3==2.99 \
  sounddevice \
  spidev \
  srt \
  tqdm \
  vosk==0.3.45 \
  websockets
if [[ -d "$SRC_BUILD_DIR/pixel_ring" ]]; then
  "$ASR_VENV/bin/pip" install -e "$SRC_BUILD_DIR/pixel_ring" || true
fi

# BLE / Microcontroller Virtual Environment
if [[ ! -d "$BLE_VENV" ]]; then
  python3 -m venv --system-site-packages "$BLE_VENV"
fi
"$BLE_VENV/bin/pip" install --upgrade pip
"$BLE_VENV/bin/pip" install bleak dbus-fast pyserial==3.5

# -----------------------------------------------------------------------------
# 9. ROS 2 Workspace Build (colcon) & Shell Aliases
# -----------------------------------------------------------------------------
echo "[9/9] Building ROS 2 Jazzy workspace and configuring ~/.bashrc aliases..."
set +u
source /opt/ros/jazzy/setup.bash
set -u

if [[ ! -f /etc/ros/rosdep/sources.list.d/20-default.list ]]; then
  sudo rosdep init || true
fi
rosdep update || true
rosdep install --from-paths "$REPO_DIR/src" --ignore-src -y || true

cd "$REPO_DIR"
colcon build --symlink-install

# Make helper scripts executable
chmod +x "$REPO_DIR/scripts/"*.sh 2>/dev/null || true

# Configure ~/.bashrc aliases idempotently
BASHRC="$USER_HOME/.bashrc"
MARKER_START="# >>> MAKIMATE ALIASES START >>>"
MARKER_END="# <<< MAKIMATE ALIASES END <<<"
if grep -q "$MARKER_START" "$BASHRC"; then
  sed -i "/$MARKER_START/,/$MARKER_END/d" "$BASHRC"
fi

cat >> "$BASHRC" << 'ALIASES'
# >>> MAKIMATE ALIASES START >>>
alias MakiMate_CU="python3 -u /home/makimate/MakiMate/docs/MakiMate-Fall-2026/MicroMate/LLM_Capture/MakiMate_CU.py"
alias test_motor="python3 -u /home/makimate/MakiMate/docs/MakiMate-Fall-2026/Test-Files/test_motor.py"
alias test_speakers="python3 -u /home/makimate/MakiMate/docs/MakiMate-Fall-2026/Test-Files/test_speakers.py"
alias turntable_capture="python3 -u /home/makimate/MakiMate/docs/MakiMate-Fall-2026/MicroMate/LLM_Capture/turntable_capture.py"
alias vision_demo="python3 -u /home/makimate/MakiMate/docs/MakiMate-Fall-2026/MicroMate/LLM_Capture/vision_demo.py"
alias Call_and_Respond_LLM="python3 -u /home/makimate/MakiMate/docs/MakiMate-Fall-2026/MicroMate/LLM_Capture/Call_and_Respond_LLM.py"
alias bt_setup="/home/makimate/MakiMate/scripts/bt_setup.sh"
alias relay-on='python3 -c "import sys; sys.path.append(\"/home/makimate/MakiMate/docs/MakiMate-Fall-2026/MicroMate/LLM_Capture\"); from MakiMate_CU import BTSerial, BT_MAC, BT_CHANNEL, send_relay_command; ser = BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=3.0); ser.connect(); send_relay_command(ser, 1); print(\"Microwave Relay -> ON (1)\"); ser.close()"'
alias relay-off='python3 -c "import sys; sys.path.append(\"/home/makimate/MakiMate/docs/MakiMate-Fall-2026/MicroMate/LLM_Capture\"); from MakiMate_CU import BTSerial, BT_MAC, BT_CHANNEL, send_relay_command; ser = BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=3.0); ser.connect(); send_relay_command(ser, 0); print(\"Microwave Relay -> OFF (0)\"); ser.close()"'
# <<< MAKIMATE ALIASES END <<<
ALIASES

echo "=================================================================="
echo " MakiMate Full Installation Complete!"
echo " Run 'source ~/.bashrc' (or reboot if group permissions changed)."
echo "=================================================================="
