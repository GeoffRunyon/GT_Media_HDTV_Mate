#!/usr/bin/env bash
set -euo pipefail

# Installs udev rule, Python venv, and optional systemd unit for Phase 4A.
# Must be run as root on Linux: sudo ./install.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
INSTALL_DIR="/opt/gtmedia-hdtv-mate"
UDEV_DST="/etc/udev/rules.d/99-gtmedia-hdtv-mate.rules"
UNIT_DST="/etc/systemd/system/gtmedia-hdtv-mate.service"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

echo "1) Installing udev rule -> ${UDEV_DST}"
install -m 0644 "${SCRIPT_DIR}/99-gtmedia-hdtv-mate.rules" "${UDEV_DST}"
udevadm control --reload-rules
udevadm trigger --attr-match=idVendor=23e2 --attr-match=idProduct=2b02

echo "2) Copying project files -> ${INSTALL_DIR}"
mkdir -p "${INSTALL_DIR}/tools" "${INSTALL_DIR}/linux/userspace_daemon"
install -m 0755 "${REPO_ROOT}/tools/poc_tuner.py" "${INSTALL_DIR}/tools/poc_tuner.py"
install -m 0755 "${SCRIPT_DIR}/atsc3_bridge.py" "${INSTALL_DIR}/linux/userspace_daemon/atsc3_bridge.py"
install -m 0755 "${SCRIPT_DIR}/atsc_huffman.py" "${INSTALL_DIR}/linux/userspace_daemon/atsc_huffman.py"
install -m 0755 "${SCRIPT_DIR}/psip_xmltv.py" "${INSTALL_DIR}/linux/userspace_daemon/psip_xmltv.py"
install -m 0755 "${SCRIPT_DIR}/hdhr_discovery.py" "${INSTALL_DIR}/linux/userspace_daemon/hdhr_discovery.py"
install -m 0755 "${SCRIPT_DIR}/tuner_daemon.py" "${INSTALL_DIR}/linux/userspace_daemon/tuner_daemon.py"

echo "3) Setting up Python venv with pyusb"
if [[ ! -d "${INSTALL_DIR}/.venv" ]]; then
  python3 -m venv "${INSTALL_DIR}/.venv"
fi
"${INSTALL_DIR}/.venv/bin/pip" install --quiet pyusb

if [[ -f "${REPO_ROOT}/firmware/dvb-usb-hdtvmate.fw" && ! -f /lib/firmware/dvb-usb-hdtvmate.fw ]]; then
  echo "4) Installing firmware -> /lib/firmware/dvb-usb-hdtvmate.fw"
  install -m 0644 "${REPO_ROOT}/firmware/dvb-usb-hdtvmate.fw" /lib/firmware/dvb-usb-hdtvmate.fw
else
  echo "4) Ensure /lib/firmware/dvb-usb-hdtvmate.fw is present before starting the service."
fi

echo "5) Installing systemd unit -> ${UNIT_DST}"
install -m 0644 "${SCRIPT_DIR}/gtmedia-hdtv-mate.service" "${UNIT_DST}"
systemctl daemon-reload

echo ""
echo "Done. Unplug/replug the HDTV Mate, then run:"
echo "  sudo systemctl enable --now gtmedia-hdtv-mate"
echo "  curl -X POST 'http://127.0.0.1:5004/lineup.post?scan=start'"
