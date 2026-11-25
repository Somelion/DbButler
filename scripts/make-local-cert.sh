#!/bin/sh
# Creates a self-signed TLS certificate for DbButler's UI, for a test
# install (Sprint 14). For anything real, use a certificate from your
# organisation's CA instead and put it in tls/ the same way.
#
#   sh scripts/make-local-cert.sh [hostname]      default: localhost
#
# Writes tls/tls.crt and tls/tls.key (or into $TLS_CERT_DIR), valid for 825
# days, for the hostname plus localhost and 127.0.0.1. Refuses to overwrite
# existing files. Then: docker compose up -d pgdba-ui
set -eu

HOST="${1:-localhost}"
case "$HOST" in
  *[!A-Za-z0-9.-]*|'') echo "Not a hostname: $HOST" >&2; exit 1 ;;
esac
DIR="${TLS_CERT_DIR:-$(dirname "$0")/../tls}"
mkdir -p "$DIR"

if [ -e "$DIR/tls.crt" ] || [ -e "$DIR/tls.key" ]; then
  echo "$DIR already has tls.crt or tls.key — remove them first if you want a new one." >&2
  exit 1
fi

umask 077
openssl req -x509 -newkey rsa:3072 -nodes -days 825 \
  -keyout "$DIR/tls.key" -out "$DIR/tls.crt" \
  -subj "/CN=$HOST" \
  -addext "subjectAltName=DNS:$HOST,DNS:localhost,IP:127.0.0.1" \
  -addext "extendedKeyUsage=serverAuth"
chmod 644 "$DIR/tls.crt"

echo "Created $DIR/tls.crt and $DIR/tls.key for $HOST."
echo "Restart the UI (docker compose up -d pgdba-ui) and open https://$HOST:${UI_HTTPS_PORT:-5443}"
