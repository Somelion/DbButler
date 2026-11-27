import { createContext, useContext, useEffect, useState } from "react";

// Light/dark theme. "system" follows the OS (prefers-color-scheme); "light"
// and "dark" pin it. The choice is written to <html data-theme> — see
// styles/tokens.css — and remembered per browser. index.html applies the
// stored value before React loads, so a pinned theme doesn't flash.
//
// Density works the same way: "comfortable" (default) or "compact", written
// to <html data-density>. Compact keeps the denser pre-UX2 text sizes and
// smaller controls for people scanning long tables.
export const THEME_STORAGE_KEY = "pgdba.theme";
export const DENSITY_STORAGE_KEY = "dbbutler.density";
const THEMES = ["system", "light", "dark"];
const DENSITIES = ["comfortable", "compact"];

const ThemeContext = createContext(null);

function readStored(key, allowed, fallback) {
  try {
    const stored = localStorage.getItem(key);
    return allowed.includes(stored) ? stored : fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Storage blocked (private mode) — the choice just won't persist.
  }
}

export function ThemeProvider({ children }) {
  const [theme, setTheme] = useState(() => readStored(THEME_STORAGE_KEY, THEMES, "system"));
  const [density, setDensity] = useState(() => readStored(DENSITY_STORAGE_KEY, DENSITIES, "comfortable"));

  useEffect(() => {
    const root = document.documentElement;
    if (theme === "system") root.removeAttribute("data-theme");
    else root.setAttribute("data-theme", theme);
    writeStored(THEME_STORAGE_KEY, theme);
  }, [theme]);

  useEffect(() => {
    const root = document.documentElement;
    if (density === "compact") root.setAttribute("data-density", "compact");
    else root.removeAttribute("data-density");
    writeStored(DENSITY_STORAGE_KEY, density);
  }, [density]);

  return (
    <ThemeContext.Provider value={{ theme, setTheme, density, setDensity }}>{children}</ThemeContext.Provider>
  );
}

export function useTheme() {
  const value = useContext(ThemeContext);
  if (!value) throw new Error("useTheme must be used inside <ThemeProvider>");
  return value;
}
