#!/bin/sh
set -eu

if [ ! -x /data/mihomo ]; then
  echo "[mihomo] downloading..."
  arch="$(uname -m)"
  case "$arch" in
    x86_64|amd64) mi_arch="amd64" ;;
    aarch64|arm64) mi_arch="arm64" ;;
    *) echo "[mihomo] unsupported architecture: $arch" >&2; exit 1 ;;
  esac
  release_tag="$(curl -fsSL --retry 3 https://api.github.com/repos/MetaCubeX/mihomo/releases/latest | jq -er '.tag_name')"
  case "$release_tag" in
    v[0-9]*) ;;
    *) echo "[mihomo] invalid release tag: $release_tag" >&2; exit 1 ;;
  esac
  url="https://github.com/MetaCubeX/mihomo/releases/download/${release_tag}/mihomo-linux-${mi_arch}-${release_tag}.gz"
  curl -fL --retry 3 -o /tmp/mihomo.gz "$url"
  gunzip -c /tmp/mihomo.gz > /data/mihomo
  chmod +x /data/mihomo
fi

export WORK_DIR=/data
export MIHOMO_BIN=/data/mihomo
export PYTHONUNBUFFERED=1

exec /opt/venv/bin/python /app/subctl.py daemon
