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
# updates the QNAP host network namespace. Only masquerade
# Tailscale CGNAT traffic destined for the QNAP LAN subnet.
# ============================================================

(
    i=0

    # Wait for tailscaled's tun interface and the QNAP LAN.
    while [ "$i" -lt 30 ]; do
        if [ -S /var/run/tailscale/tailscaled.sock ] &&
           ip link show tun >/dev/null 2>&1 &&
           ip link show qvs0 >/dev/null 2>&1; then
            break
        fi

        sleep 2
        i=$((i + 1))
    done

    if [ -S /var/run/tailscale/tailscaled.sock ] &&
       ip link show tun >/dev/null 2>&1 &&
       ip link show qvs0 >/dev/null 2>&1; then

        if ! command -v iptables-legacy >/dev/null 2>&1; then
            echo "[Container] WARNING: iptables-legacy not found; Tailscale subnet NAT skipped."
        elif iptables-legacy -t nat -C POSTROUTING \
            -s 100.64.0.0/10 \
            -d 192.168.10.0/26 \
            -o qvs0 \
            -j MASQUERADE 2>/dev/null; then
            echo "[Container] Tailscale subnet NAT rule already exists."
        elif iptables-legacy -t nat -I POSTROUTING 1 \
            -s 100.64.0.0/10 \
            -d 192.168.10.0/26 \
            -o qvs0 \
            -j MASQUERADE; then
            echo "[Container] Tailscale subnet NAT rule installed."
        else
            echo "[Container] ERROR: failed to install Tailscale subnet NAT rule."
        fi
    else
        echo "[Container] Tailscale subnet NAT skipped; Tailscale or QNAP LAN interface unavailable."
    fi
) &

exec /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
