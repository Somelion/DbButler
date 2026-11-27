# UI smoke test (Playwright)

A read-only walk through every screen of a **running** DbButler. It logs in,
follows each navigation link, and checks:

- the browser title is specific to the screen
- no error-boundary fallback is showing
- the UX thresholds from `docs/ux_review/UX_AUDIT_REPORT.md`

It never starts DbButler and never clicks an action button. Start the stack
yourself first. Use a test account; nothing here stores credentials.

Run it in Docker, from the `ui/` folder (bash):

```bash
docker run --rm --network host \
  -e DBBUTLER_URL=http://localhost:5173 \
  -e DBBUTLER_USER=<test user> -e DBBUTLER_PASSWORD=<test password> \
  -v "$(pwd)/e2e:/e2e:ro" mcr.microsoft.com/playwright:v1.52.0-noble \
  bash -c "cp -r /e2e /run-e2e && cd /run-e2e && npm install --no-audit --no-fund && npx playwright test"
```

On Docker Desktop for Windows/macOS, `--network host` may not reach the
host. Use `-e DBBUTLER_URL=http://host.docker.internal:5173` instead.

The target-size and font thresholds are soft assertions, so one run lists
every screen that misses them. Query History must also stay under 120
interactive elements (UX4).

Other checks:
- Ctrl+K and `?`.
- The rail fits at 768px height.
- No sideways scroll at 1280, 1024 or 640px.
- Collapse navigation works.
