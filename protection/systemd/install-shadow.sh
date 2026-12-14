#!/bin/sh
# The operator installs a root-owned immutable checkout and venv first.
# This script installs the unit only. It never starts it or imports production data.
set -eu
cd /opt/sda-protection/release
test -x /opt/sda-protection/venv/bin/python
test -z "$(git status --porcelain --untracked-files=normal)"
test -n "${APPROVED_SHA:?Supply the independently verified green SHA}"
test "$(git rev-parse HEAD)" = "$APPROVED_SHA"
install -d -m 0755 /etc/sda-protection
if [ ! -e /etc/sda-protection/shadow.env ]; then
    install -m 0640 protection/systemd/shadow.env.example /etc/sda-protection/shadow.env
fi
install -m 0644 protection/systemd/sda-protection-shadow.service /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/sda-protection-shadow.service
systemctl daemon-reload
printf '%s\n' 'Installed only. Configure shadow.env, read-only snapshot input and monitoring before Stage A.'
