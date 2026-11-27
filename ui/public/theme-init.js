// Apply a pinned light/dark theme before first paint (see src/theme.jsx).
// A plain, render-blocking script loaded from index.html — a file rather
// than an inline <script> so the Content-Security-Policy can allow scripts
// from 'self' only (security audit 2026-11-25, M5).
// Also applies the Compact density the same way, so text doesn't jump size.
try {
  const theme = localStorage.getItem("pgdba.theme");
  if (theme === "light" || theme === "dark") document.documentElement.setAttribute("data-theme", theme);
  if (localStorage.getItem("dbbutler.density") === "compact") {
    document.documentElement.setAttribute("data-density", "compact");
  }
} catch {
  // Storage blocked: the theme follows the system setting, density is comfortable.
}
