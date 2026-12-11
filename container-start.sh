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
# ZEROTIER ONE
# Start the daemon manually because this container does not run systemd.
# Its identity/configuration is persisted in /var/lib/zerotier-one.
# ============================================================

if [ -x /usr/sbin/zerotier-one ]; then
    echo "[Container] Menjalankan ZeroTier One..."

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
            echo "[Container] ZeroTier One aktif."
            /usr/sbin/zerotier-cli info
        else
            echo "[Container] PERINGATAN: ZeroTier daemon belum merespons. Container tetap melanjutkan startup."
        fi
    else
        echo "[Container] ZeroTier One sudah aktif."
    fi
fi

exec /hostconfig/startup.sh