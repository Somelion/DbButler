#!/bin/sh
# Runs from the nginx image's /docker-entrypoint.d/ before nginx starts
# (Sprint 14: HTTPS for an on-prem install).
#
# With a certificate mounted at /etc/dbbutler/tls (tls.crt and tls.key —
# TLS_CERT_DIR in .env, ./tls by default), DbButler is served over HTTPS on
# port 443 and port 80 only redirects to it. Without one, the image's plain
# HTTP server stays (fine for a local trial). PUBLIC_HTTPS_PORT is the host
# port the browser uses for HTTPS (UI_HTTPS_PORT), so the redirect lands on
# the right port.
set -e

TLS_DIR=/etc/dbbutler/tls
SERVERS=/etc/nginx/dbbutler/servers

if [ ! -s "$TLS_DIR/tls.crt" ] || [ ! -s "$TLS_DIR/tls.key" ]; then
  echo "30-tls: no certificate in $TLS_DIR — serving plain HTTP on port 80"
  exit 0
fi

PORT="${PUBLIC_HTTPS_PORT:-443}"
case "$PORT" in
  ''|*[!0-9]*) echo "30-tls: PUBLIC_HTTPS_PORT must be a number, got '$PORT'" >&2; exit 1 ;;
esac
if [ "$PORT" = "443" ]; then SUFFIX=""; else SUFFIX=":$PORT"; fi

cat > "$SERVERS/http.conf" <<EOF
# Written by 30-tls.sh: HTTP only redirects to HTTPS.
server {
    listen 80;
    server_name _;
    server_tokens off;
    return 301 https://\$host$SUFFIX\$request_uri;
}
EOF

cat > "$SERVERS/https.conf" <<'EOF'
# Written by 30-tls.sh from the certificate in /etc/dbbutler/tls.
server {
    listen 443 ssl;
    http2 on;
    server_name _;

    ssl_certificate /etc/dbbutler/tls/tls.crt;
    ssl_certificate_key /etc/dbbutler/tls/tls.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_cache shared:dbbutler_tls:10m;
    ssl_session_timeout 1d;
    ssl_session_tickets off;

    add_header Strict-Transport-Security "max-age=31536000" always;
    include /etc/nginx/dbbutler/app.conf;
}
EOF

echo "30-tls: certificate found — serving HTTPS on 443 (browser port $PORT), HTTP redirects to it"
