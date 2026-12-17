#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

case "$(uname -m)" in
  aarch64|arm64) ;;
  *)
    printf 'This Raspberry Pi 4 bundle needs 64-bit ARM Linux (aarch64); detected %s.\n' "$(uname -m)" >&2
    exit 1
    ;;
esac

ENGINE="$PROJECT_DIR/engines/stockfish/linux-arm64/stockfish"
SYSTEM_ENGINE="$(command -v stockfish || true)"
if [[ -z "$SYSTEM_ENGINE" && -x /usr/games/stockfish ]]; then SYSTEM_ENGINE=/usr/games/stockfish; fi
if [[ -z "$SYSTEM_ENGINE" && -x /usr/bin/stockfish ]]; then SYSTEM_ENGINE=/usr/bin/stockfish; fi
if [[ -n "$SYSTEM_ENGINE" ]]; then
  printf 'Using the Stockfish engine already installed on this Raspberry Pi: %s\n' "$SYSTEM_ENGINE"
elif [[ -f "$ENGINE" ]]; then
  chmod +x "$ENGINE"
  printf 'Using the Stockfish binary already present in this project folder.\n'
else
  printf 'Stockfish is not installed. Install Stockfish on the Pi before starting the app.\n' >&2
  exit 1
fi

sudo apt-get update
sudo apt-get install -y \
  python3-full python3-venv python3-tk python3-opencv python3-numpy \
  python3-pil.imagetk openssh-server

python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements-pi.txt
chmod +x install-pi.sh run-pi.sh

APP_USER="${SUDO_USER:-$USER}"
if ! id -nG "$APP_USER" | tr ' ' '\n' | grep -qx dialout; then
  sudo usermod -aG dialout "$APP_USER"
  printf '\nAdded %s to dialout so the service can access the Game Control ESP32 USB port.\n' "$APP_USER"
fi

SYSTEMD_PROJECT_DIR="${PROJECT_DIR// /\\x20}"
sudo tee /etc/systemd/system/chess-arm-dashboard.service >/dev/null <<EOF
[Unit]
Description=Chess Arm Raspberry Pi web dashboard
After=network.target
Wants=network.target

[Service]
Type=simple
User=$APP_USER
WorkingDirectory=$SYSTEMD_PROJECT_DIR
Environment=PYTHONUNBUFFERED=1
Environment=CHESS_ARM_WEB_HOST=0.0.0.0
Environment=CHESS_ARM_WEB_PORT=8765
ExecStart=$SYSTEMD_PROJECT_DIR/.venv/bin/python -X faulthandler -u pi_web.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable ssh
sudo systemctl enable chess-arm-dashboard.service
sudo systemctl restart ssh
sudo systemctl restart chess-arm-dashboard.service

printf '\nDashboard installed and started at boot.\n'
printf 'Open http://raspberrypi.local:8765 from a laptop on the same network.\n'
printf 'If the hostname does not resolve, use the Pi IP from hostname -I.\n'
