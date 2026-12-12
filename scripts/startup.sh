#!/bin/bash

echo "[Startup] Mengosongkan application logs..."

find /var/log/app_logs \
    -type f \
    -name '*.log' \
    -exec truncate -s 0 {} \;

echo "[Startup] Log sudah dikosongkan."

# ============================================================
# TAILSCALE SUBNET ROUTER SNAT (QNAP HOST NETWORK)
#
# The container uses network_mode: host, so iptables-legacy
# updates the QNAP host network namespace. Keep retrying until
# Tailscale and the QNAP LAN are ready, and re-check periodically
# in case the rule is removed by a host firewall reload.
# ============================================================

(
    nat_ready=0

    while true; do
        if [ -S /var/run/tailscale/tailscaled.sock ] &&
           ip link show tun >/dev/null 2>&1 &&
           ip link show qvs0 >/dev/null 2>&1; then

            if ! command -v iptables-legacy >/dev/null 2>&1; then
                if [ "$nat_ready" -ne -1 ]; then
                    echo "[Container] ERROR: iptables-legacy not found; Tailscale subnet NAT is waiting."
                    nat_ready=-1
                fi
            elif iptables-legacy -t nat -C POSTROUTING \\
                -s 100.64.0.0/10 \\
                -d 192.168.10.0/26 \\
                -o qvs0 \\
                -j MASQUERADE 2>/dev/null; then
                if [ "$nat_ready" -ne 1 ]; then
                    echo "[Container] Tailscale subnet NAT rule is active."
                fi
                nat_ready=1
            elif iptables-legacy -t nat -I POSTROUTING 1 \\
                -s 100.64.0.0/10 \\
                -d 192.168.10.0/26 \\
                -o qvs0 \\
                -j MASQUERADE; then
                echo "[Container] Tailscale subnet NAT rule installed."
                nat_ready=1
            else
                if [ "$nat_ready" -ne 0 ]; then
                    echo "[Container] WARNING: unable to install Tailscale subnet NAT rule; retrying."
                fi
                nat_ready=0
            fi
        else
            nat_ready=0
        fi

        sleep 10
    done
) &
exec /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
