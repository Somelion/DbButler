// WCAG contrast check for the design tokens, in both themes (UX2, F18).
//
//   node scripts/check-contrast.mjs        (or: npm run check:contrast)
//
// Reads src/styles/tokens.css, resolves the light palette (:root) and the
// dark palette (:root[data-theme="dark"], which the "follow the OS" block
// must mirror), converts every oklch() colour to sRGB and checks the pairs
// the UI actually uses:
//   text      — 4.5:1 (WCAG 1.4.3 AA, normal-size text)
//   non-text  — 3:1   (WCAG 1.4.11: icons, status dots, focus ring, chart lines)
// Advisory pairs (input/card borders) are reported but don't fail the run:
// a component boundary only needs 3:1 when it's the sole cue that the
// control is there, and our inputs also differ by fill.
// Exits 1 when a required pair fails, so it can run in CI.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const tokensPath = fileURLToPath(new URL("../src/styles/tokens.css", import.meta.url));
const css = readFileSync(tokensPath, "utf8");

// The body of the first rule whose selector matches exactly (top-level).
function block(selector) {
  const start = css.indexOf(`${selector} {`);
  if (start < 0) throw new Error(`No "${selector}" block in tokens.css`);
  let depth = 0;
  for (let i = css.indexOf("{", start); i < css.length; i++) {
    if (css[i] === "{") depth++;
    else if (css[i] === "}" && --depth === 0) return css.slice(css.indexOf("{", start) + 1, i);
  }
  throw new Error(`Unbalanced braces after "${selector}"`);
}

function declarations(body) {
  const out = {};
  for (const m of body.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)) out[m[1]] = m[2].trim();
  return out;
}

const light = declarations(block(":root"));
const dark = { ...light, ...declarations(block(':root[data-theme="dark"]')) };

// The OS-preference dark block must equal the pinned-dark block.
const osDarkStart = css.indexOf('@media (prefers-color-scheme: dark)');
const osDark = declarations(css.slice(osDarkStart, css.indexOf(':root[data-theme="dark"] {')));
const drift = Object.keys(osDark).filter((k) => osDark[k] !== dark[k]);

function resolve(palette, name, seen = new Set()) {
  const value = palette[name];
  if (value === undefined) throw new Error(`Unknown token ${name}`);
  const ref = value.match(/^var\((--[\w-]+)\)$/);
  if (!ref) return value;
  if (seen.has(name)) throw new Error(`Cycle at ${name}`);
  seen.add(name);
  return resolve(palette, ref[1], seen);
}

// oklch(L% C H) -> linear sRGB (clipped to gamut). Björn Ottosson's OKLab.
function oklchToLinear(value) {
  const m = value.match(/^oklch\(\s*([\d.]+)%\s+([\d.]+)\s+([\d.]+)\s*(?:\/\s*[\d.]+%?)?\)$/);
  if (!m) throw new Error(`Not an oklch() colour: ${value}`);
  const L = Number(m[1]) / 100;
  const C = Number(m[2]);
  const h = (Number(m[3]) * Math.PI) / 180;
  const a = C * Math.cos(h);
  const b = C * Math.sin(h);
  const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const mm = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3;
  const clip = (v) => Math.min(1, Math.max(0, v));
  return [
    clip(4.0767416621 * l - 3.3077115913 * mm + 0.2309699292 * s),
    clip(-1.2684380046 * l + 2.6097574011 * mm - 0.3413193965 * s),
    clip(-0.0041960863 * l - 0.7034186147 * mm + 1.707614701 * s),
  ];
}

const luminance = ([r, g, b]) => 0.2126 * r + 0.7152 * g + 0.0722 * b;

function contrast(palette, fg, bg) {
  const l1 = luminance(oklchToLinear(resolve(palette, fg)));
  const l2 = luminance(oklchToLinear(resolve(palette, bg)));
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

const SURFACES = ["--bg", "--card", "--row-bg", "--surface-sunken", "--input-bg"];
const STATUSES = ["healthy", "critical", "attention", "info", "unknown"];

const checks = [];
const add = (kind, fg, bgs, min) => bgs.forEach((bg) => checks.push({ kind, fg, bg, min }));

// Text
add("text", "--text", SURFACES, 4.5);
add("text", "--text-secondary", SURFACES, 4.5);
add("text", "--text-muted", ["--bg", "--card", "--row-bg"], 4.5);
add("text", "--accent", ["--bg", "--card", "--row-bg"], 4.5); // links, button-link
add("text", "--on-accent", ["--accent", "--accent-hover"], 4.5); // primary buttons, selected segment
add("text", "--accent", ["--accent-tint"], 4.5);
for (const s of STATUSES) add("text", `--${s}-text`, [`--${s}-bg`], 4.5);
for (let i = 1; i <= 8; i++) add("text", `--column-${i}-text`, [`--column-${i}-bg`], 4.5);
// Non-text
add("non-text", "--focus-ring", ["--bg", "--card"], 3);
add("non-text", "--border-control", ["--bg", "--card", "--input-bg"], 3); // text-field outlines
for (const s of STATUSES.filter((x) => x !== "unknown")) add("non-text", `--${s}-solid`, ["--card"], 3);
for (let i = 1; i <= 7; i++) add("non-text", `--chart-${i}`, ["--card"], 3);
// Advisory
add("advisory", "--border-strong", ["--card", "--input-bg"], 3);
add("advisory", "--border", ["--card", "--input-bg"], 3);

let failures = 0;
for (const [name, palette] of [
  ["light", light],
  ["dark", dark],
]) {
  console.log(`\n== ${name} theme`);
  for (const c of checks) {
    const ratio = contrast(palette, c.fg, c.bg);
    const ok = ratio >= c.min;
    if (!ok && c.kind !== "advisory") failures++;
    if (!ok || process.argv.includes("--all")) {
      const tag = ok ? "ok  " : c.kind === "advisory" ? "warn" : "FAIL";
      console.log(`${tag} ${c.kind.padEnd(8)} ${c.fg} on ${c.bg}: ${ratio.toFixed(2)}:1 (needs ${c.min}:1)`);
    }
  }
}

if (drift.length) {
  failures += drift.length;
  console.log(`\nFAIL the prefers-color-scheme dark block differs from [data-theme="dark"]: ${drift.join(", ")}`);
}

console.log(
  failures
    ? `\n${failures} required contrast check(s) failed.`
    : `\nAll ${checks.filter((c) => c.kind !== "advisory").length * 2} required checks pass in both themes.`
);
process.exit(failures ? 1 : 0);
