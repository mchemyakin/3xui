#!/usr/bin/env bash
set -euo pipefail

[[ "$(cat /usr/share/sota-device/version)" == "1.8.11+1892" ]]
[[ -x /usr/bin/sotavpn ]]
[[ -x /usr/libexec/sota-connect/kittend ]]
[[ -x /usr/bin/Xvfb ]]
[[ -x /usr/bin/dbus-daemon ]]
[[ -x /usr/bin/gnome-keyring-daemon ]]
[[ -x /usr/bin/openbox ]]
[[ -x /usr/bin/tesseract ]]
[[ ! -s /etc/machine-id ]]
[[ ! -s /var/lib/dbus/machine-id ]]
[[ ! -e /etc/systemd/system/multi-user.target.wants/sota-connect.service ]]
[[ ! -e /run/sota-connect/kittend.sock ]]
[[ -z "$(ls -A /var/lib/sota-connect)" ]]
[[ ! -e /home/sota/.config ]]
[[ ! -e /home/sota/.local ]]

printf 'image_validation=ok\n'
