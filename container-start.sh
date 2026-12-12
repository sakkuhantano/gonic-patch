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
# SELECTABLE VPN PROVIDER
# VPN_PROVIDER=zerotier | tailscale | none
# Only one VPN daemon is started in this container.
# ============================================================

VPN_PROVIDER="${VPN_PROVIDER:-zerotier}"
VPN_PROVIDER="$(printf '%s' "$VPN_PROVIDER" | tr '[:upper:]' '[:lower:]')"

case "$VPN_PROVIDER" in
    zerotier)
        echo "[Container] VPN provider: ZeroTier"

        if [ -x /usr/sbin/zerotier-one ]; then
            mkdir -p /var/lib/zerotier-one
            if ! /usr/sbin/zerotier-cli info >/dev/null 2>&1; then
                /usr/sbin/zerotier-one -d

                ZT_READY=0
                for i in $(seq 1 30); do
                    if /usr/sbin/zerotier-cli info >/dev/null 2>&1; then
                        ZT_READY=1
                        break
                    fi
                    sleep 1
                done

                if [ "$ZT_READY" -eq 1 ]; then
                    echo "[Container] ZeroTier aktif."
                    /usr/sbin/zerotier-cli info
                    if [ -n "${ZEROTIER_NETWORK_ID:-}" ]; then
                        /usr/sbin/zerotier-cli join "$ZEROTIER_NETWORK_ID"
                    fi
                else
                    echo "[Container] PERINGATAN: ZeroTier belum merespons."
                fi
            else
                echo "[Container] ZeroTier sudah aktif."
            fi
        else
            echo "[Container] ERROR: binary ZeroTier tidak ditemukan."
        fi
        ;;

    tailscale)
        echo "[Container] VPN provider: Tailscale"

        if command -v tailscaled >/dev/null 2>&1; then
            mkdir -p /var/lib/tailscale /var/run/tailscale

            tailscaled \
                --state=/var/lib/tailscale/tailscaled.state \
                --socket=/var/run/tailscale/tailscaled.sock \
                --tun= tun >/var/log/app_logs/tailscaled.log 2>&1 &

            TS_READY=0
            for i in $(seq 1 30); do
                if tailscale --socket=/var/run/tailscale/tailscaled.sock status >/dev/null 2>&1; then
                    TS_READY=1
                    break
                fi
                sleep 1
            done

            if [ "$TS_READY" -eq 1 ]; then
                if [ -n "${TAILSCALE_AUTHKEY:-}" ]; then
                    tailscale --socket=/var/run/tailscale/tailscaled.sock up \
                        --authkey="$TAILSCALE_AUTHKEY" \
                        --hostname="${TAILSCALE_HOSTNAME:-qnap-ubuntu-services}" \
                        --accept-dns=false
                else
                    echo "[Container] TAILSCALE_AUTHKEY belum diisi."
                    echo "[Container] Jalankan login Tailscale dari dalam container setelah startup:"
                    echo "  tailscale --socket=/var/run/tailscale/tailscaled.sock up --hostname=${TAILSCALE_HOSTNAME:-qnap-ubuntu-services} --accept-dns=false"
                fi
            else
                echo "[Container] PERINGATAN: tailscaled belum siap. Lihat /var/log/app_logs/tailscaled.log"
            fi
        else
            echo "[Container] ERROR: tailscaled tidak ditemukan."
        fi
        ;;

    none|off|disabled)
        echo "[Container] VPN dinonaktifkan (VPN_PROVIDER=$VPN_PROVIDER)."
        ;;

    *)
        echo "[Container] ERROR: VPN_PROVIDER tidak valid: $VPN_PROVIDER"
        echo "[Container] Pilihan yang didukung: zerotier, tailscale, none"
        ;;
esac

exec /hostconfig/startup.sh