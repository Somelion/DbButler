# TLS certificate for the UI

Put the certificate and its private key here to serve DbButler over HTTPS:

- `tls.crt`: the certificate, with any intermediate certificates appended (PEM)
- `tls.key`: its private key (PEM, unencrypted)

Then restart the UI container (`docker compose up -d pgdba-ui`). DbButler then answers on
`https://<host>:5443` (`UI_HTTPS_PORT` in `.env`), and plain HTTP on `UI_PORT` only redirects there.
Without these two files the UI serves plain HTTP, which is fine for a local trial.

- Use a certificate from your organisation's CA for anything real.
- For a test, `sh scripts/make-local-cert.sh <hostname>` creates a self-signed one. Browsers warn
  about it until you trust it.
- A different directory can be used with `TLS_CERT_DIR` in `.env`.

Nothing in this directory except this README is committed to git (see `.gitignore`).
