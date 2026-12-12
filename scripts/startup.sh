#!/bin/bash

echo "[Startup] Mengosongkan application logs..."

find /var/log/app_logs \
    -type f \
    -name '*.log' \
    ! -name 'zerotier-one.log' \
    ! -name 'tailscaled.log' \
    -exec truncate -s 0 {} \;

echo "[Startup] Log sudah dikosongkan."

# ============================================================
# VPN SUBNET-ROUTER RULES
#
# container-start.sh has already applied the saved VPN provider
# before startup.sh is executed. The Python VPN manager detects
# which daemon is actually running and installs only that
# provider's rules (or removes both sets when VPN is disabled).
# The same sync function is called again whenever the Web UI
# switches providers.
# ============================================================

echo "[Container] Synchronizing VPN subnet-router rules..."

if [ -x /usr/bin/python3 ] && [ -f /usr/local/bin/asterisk-monitor.py ]; then
    if /usr/bin/python3 /usr/local/bin/asterisk-monitor.py --sync-vpn-rules; then
        echo "[Container] VPN network rules synchronized."
    else
        echo "[Container] WARNING: VPN network rules could not be fully synchronized."
    fi
else
    echo "[Container] WARNING: VPN manager/Python 3 not found; network rules were not synchronized."
fi

exec /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
