#!/bin/bash

echo "[Startup] Mengosongkan application logs..."

find /var/log/app_logs \
    -type f \
    -name '*.log' \
    -exec truncate -s 0 {} \;

echo "[Startup] Log sudah dikosongkan."

exec /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
