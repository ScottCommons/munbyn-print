#!/bin/sh
# Render linux/systemd/*.service.in for this checkout and user, install them, reload systemd.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
repo=$(dirname "$here")
user=${SUDO_USER:-$(id -un)}
home=$(getent passwd "$user" | cut -d: -f6)
# Paths go into sed and into unquoted systemd lines: keep them plain.
for path in "$repo" "$home"; do
  case "$path" in
    *[[:space:]]* | *'&'* | *'|'* | *'\'* | *'%'*)
      echo "error: '$path' contains a space or one of & | \\ %; move the checkout to a plain path" >&2
      exit 1 ;;
  esac
done
for unit in munbyn-ble-bridge munbyn-ha-health; do
  sed -e "s|@REPO@|$repo|g" -e "s|@USER@|$user|g" -e "s|@HOME@|$home|g" \
    "$here/systemd/$unit.service.in" | sudo tee "/etc/systemd/system/$unit.service" >/dev/null
  echo "installed /etc/systemd/system/$unit.service"
done
sudo systemctl daemon-reload
echo "start with: sudo systemctl enable --now munbyn-ble-bridge   (and munbyn-ha-health for Home Assistant)"
