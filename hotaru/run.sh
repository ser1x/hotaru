#!/bin/sh
set -eu

# s6-overlay can launch this entrypoint as a child process. In that case run
# the app directly instead of entering s6-overlay-suexec, which requires PID 1.
if [ "$$" != "1" ]; then
  echo "[run.sh] PID $$ != 1: запуск приложения напрямую"
fi

if [ ! -x /data/mihomo ]; then
  echo "[mihomo] downloading..."
  arch="$(uname -m)"
  case "$arch" in
    x86_64|amd64) mi_arch="amd64" ;;
    aarch64|arm64) mi_arch="arm64" ;;
    *) echo "[mihomo] unsupported architecture: $arch" >&2; exit 1 ;;
  esac
  url="https://github.com/MetaCubeX/mihomo/releases/latest/download/mihomo-linux-${mi_arch}-gnu.gz"
  curl -fL --retry 3 -o /tmp/mihomo.gz "$url"
  gunzip -c /tmp/mihomo.gz > /data/mihomo
  chmod +x /data/mihomo
fi

export WORK_DIR=/data
export MIHOMO_BIN=/data/mihomo
export PYTHONUNBUFFERED=1

exec /opt/venv/bin/python /app/subctl.py daemon
