#!/usr/bin/env bash
set -euo pipefail

install -m 644 /opt/mfd/app/deploy/mfd.service /etc/systemd/system/mfd.service
systemctl daemon-reload
systemctl enable --now mfd
systemctl is-active mfd
