#!/bin/bash

echo "[Container] Membuat symlink scripts..."

ln -sf /hostconfig/media_watcher.sh /usr/local/bin/media_watcher.sh
ln -sf /hostconfig/start-dsm.sh /usr/local/bin/start-dsm.sh
ln -sf /hostconfig/main_script.py /usr/local/bin/main_script.py
ln -sf /hostconfig/asterisk-monitor.py /usr/local/bin/asterisk-monitor.py
ln -sf /hostconfig/start-gonic.sh /usr/local/bin/start-gonic.sh

echo "[Container] Symlink scripts selesai."

if [ -f /root/.aria2/aria2.session ]; then
    chown slskd:users /root/.aria2/aria2.session
fi

echo "[Container] Permission aria2 selesai."

# PHP-FPM runtime directory
#mkdir -p /run/php
#chown slskd:users /run/php

#echo "[Container] PHP-FPM runtime directory siap."

# ============================================================
# VPN PROVIDER
# The same manager is used by startup and the Web UI API.
# A saved Web UI selection in /var/lib/vpn-manager/vpn-manager.json takes
# precedence over the initial VPN_PROVIDER environment variable.
# ============================================================

echo "[Container] Applying saved VPN provider configuration..."

if [ -x /usr/bin/python3 ] && [ -f /usr/local/bin/asterisk-monitor.py ]; then
    python3 /usr/local/bin/asterisk-monitor.py --init-vpn
else
    echo "[Container] WARNING: VPN manager script or Python 3 not found."
fi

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
        elif iptables-legacy -t nat -C POSTROUTING \\
            -s 100.64.0.0/10 \\
            -d 192.168.10.0/26 \\
            -o qvs0 \\
            -j MASQUERADE 2>/dev/null; then
            echo "[Container] Tailscale subnet NAT rule already exists."
        elif iptables-legacy -t nat -I POSTROUTING 1 \\
            -s 100.64.0.0/10 \\
            -d 192.168.10.0/26 \\
            -o qvs0 \\
            -j MASQUERADE; then
            echo "[Container] Tailscale subnet NAT rule installed."
        else
            echo "[Container] ERROR: failed to install Tailscale subnet NAT rule."
        fi
    else
        echo "[Container] Tailscale subnet NAT skipped; Tailscale or QNAP LAN interface unavailable."
    fi
) &

exec /hostconfig/startup.sh