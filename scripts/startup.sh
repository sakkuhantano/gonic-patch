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
# Wait for Tailscale's tun interface and QNAP LAN interface,
# install the host NAT rule once, then exit. This avoids a
# permanent background polling process.
# ============================================================

(
    attempt=0
    max_attempts=120

    echo "[Container] Waiting for Tailscale tun and QNAP qvs0 interfaces..."

    while [ "$attempt" -lt "$max_attempts" ]; do
        if ip link show tun >/dev/null 2>&1 &&
           ip link show qvs0 >/dev/null 2>&1; then
            break
        fi

        sleep 5
        attempt=$((attempt + 1))
    done

    if ! ip link show tun >/dev/null 2>&1 ||
       ! ip link show qvs0 >/dev/null 2>&1; then
        echo "[Container] ERROR: Tailscale tun/qvs0 not ready after 10 minutes; NAT rule was not installed."
        exit 1
    fi

    if ! command -v iptables-legacy >/dev/null 2>&1; then
        echo "[Container] ERROR: iptables-legacy not found; Tailscale subnet NAT was not installed."
        exit 1
    fi

    if iptables-legacy -t nat -C POSTROUTING \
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
        exit 1
    fi
) &

# ============================================================
# ZEROTIER SUBNET ROUTER - QNAP LOCAL-IP REPLY POLICY ROUTING
#
# QNAP has a source-based policy rule (priority 20011) for
# 192.168.10.2 that sends replies via the LAN gateway. This
# more-specific exception routes replies destined for ZeroTier
# clients through the main table (ZeroTier interface).
#
# Install once; no need to wait for the ZeroTier interface
# because its connected route is added when ZeroTier joins.
# ============================================================

(
    attempt=0
    max_attempts=120

    echo "[Container] Waiting for QNAP qvs0 before ZeroTier policy rule..."

    while [ "$attempt" -lt "$max_attempts" ]; do
        if ip link show qvs0 >/dev/null 2>&1; then
            break
        fi

        sleep 5
        attempt=$((attempt + 1))
    done

    if ! ip link show qvs0 >/dev/null 2>&1; then
        echo "[Container] ERROR: QNAP qvs0 not ready after 10 minutes; ZeroTier policy rule was not installed."
        exit 1
    fi

    if ip rule show | grep -Eq '^[[:space:]]*20006: from 192\.168\.10\.2 to 10\.147\.20\.0/24 lookup main$'; then
        echo "[Container] ZeroTier policy-routing exception already exists."
    elif ip rule add priority 20006 \
        from 192.168.10.2/32 \
        to 10.147.20.0/24 \
        lookup main; then
        ip route flush cache >/dev/null 2>&1 || true
        echo "[Container] ZeroTier policy-routing exception installed."
    else
        echo "[Container] ERROR: failed to install ZeroTier policy-routing exception."
        exit 1
    fi
) &

exec /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
