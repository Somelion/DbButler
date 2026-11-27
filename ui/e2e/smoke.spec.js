import { expect, test } from "@playwright/test";

// UX smoke test (UX2, UX3). Read-only: it logs in, visits every screen (the
// navigation rail, section tabs and the account menu's Setup links) and
// measures each one — it never clicks an action. UX3 adds the keyboard
// (Ctrl+K, ?) and layout (rail height, narrow windows) checks.
//
// Per screen:
//   - the browser tab title is screen-specific (UX1, WCAG 2.4.2)
//   - no error-boundary fallback is showing (UX1)
//   - the UX probe thresholds from docs/ux_review/UX_AUDIT_REPORT.md:
//       smallest text ≥ 11px, most common text size ≥ 13px,
//       < 5% of interactive elements under 24px, 0 text-contrast failures
// Threshold misses are soft assertions, so one run reports every screen.
// Query History must also stay under 120 interactive elements (UX4, F13).

const USER = process.env.DBBUTLER_USER;
const PASSWORD = process.env.DBBUTLER_PASSWORD;
// UX4 made Query History's list a one-Tab-stop table; no screen is exempt now.
const SMALL_TARGET_EXEMPT = [];
// UX4 (F13): at most this many interactive elements on these screens.
const MAX_INTERACTIVE = { "/query-history": 120 };

test.skip(!USER || !PASSWORD, "Set DBBUTLER_USER and DBBUTLER_PASSWORD (a test account) to run the smoke test.");

// Runs in the page. Same measurements as docs/ux_review/ux-probe.js, with
// one refinement: a checkbox/radio inside a <label> is measured by its label,
// since the whole label is the click target.
function probe() {
  const cv = document.createElement("canvas");
  cv.width = cv.height = 1;
  const cx = cv.getContext("2d", { willReadFrequently: true });
  const rgb = (c) => {
    cx.clearRect(0, 0, 1, 1);
    cx.fillStyle = "#000";
    cx.fillStyle = c;
    cx.fillRect(0, 0, 1, 1);
    const d = cx.getImageData(0, 0, 1, 1).data;
    return [d[0], d[1], d[2], d[3] / 255];
  };
  const lum = ([r, g, b]) => {
    const f = (v) => ((v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const bgOf = (el) => {
    for (; el && el.nodeType === 1; el = el.parentElement) {
      const c = rgb(getComputedStyle(el).backgroundColor);
      if (c[3] > 0.5) return c;
    }
    return rgb(getComputedStyle(document.body).backgroundColor);
  };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none";
  };

  const sizes = {};
  const lowContrast = [];
  const seen = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n; (n = walker.nextNode()); ) {
    const text = n.textContent.trim();
    const el = n.parentElement;
    if (!text || seen.has(el) || !visible(el) || el.closest("svg")) continue;
    seen.add(el);
    const s = getComputedStyle(el);
    const size = parseFloat(s.fontSize);
    sizes[size] = (sizes[size] || 0) + 1;
    const l1 = lum(rgb(s.color));
    const l2 = lum(bgOf(el));
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const large = size >= 24 || (size >= 18.66 && +s.fontWeight >= 700);
    if (ratio < (large ? 3 : 4.5)) lowContrast.push(`${text.slice(0, 30)} (${ratio.toFixed(2)}:1)`);
  }

  const interactive = [
    ...document.querySelectorAll("button,a[href],input,select,textarea,[role=button],[role=tab],[role=radio]"),
  ].filter(visible);
  const small = interactive.filter((e) => {
    const target = (e.type === "checkbox" || e.type === "radio") && e.closest("label") ? e.closest("label") : e;
    const r = target.getBoundingClientRect();
    return r.height < 23.5 || r.width < 23.5;
  });

  const common = Object.entries(sizes).sort((a, b) => b[1] - a[1])[0];
  return {
    title: document.title,
    smallestFont: Math.min(...Object.keys(sizes).map(Number)),
    commonFont: common ? Number(common[0]) : null,
    interactive: interactive.length,
    small: small.length,
    smallExamples: small.slice(0, 5).map((e) => (e.textContent.trim() || e.getAttribute("aria-label") || e.tagName).slice(0, 30)),
    lowContrast: lowContrast.slice(0, 5),
  };
}

// English UI, default density and an expanded rail, whatever the browser says.
async function login(page) {
  await page.addInitScript(() => {
    try {
      localStorage.setItem("dbbutler.language", "en");
      localStorage.removeItem("dbbutler.density");
      localStorage.removeItem("dbbutler.nav");
    } catch {
      /* storage blocked */
    }
  });
  await page.goto("/");
  await page.getByLabel("Username").fill(USER);
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
}

test("every screen: title, no crash, UX thresholds", async ({ page }) => {
  await login(page);

  // Every screen: the rail's entries, the section tabs found on the way
  // (History, Queries, Indexes — UX3) and the Setup links in the account
  // menu.
  const hrefsIn = (locator) => locator.evaluateAll((links) => links.map((a) => a.getAttribute("href")));
  const queue = await hrefsIn(page.getByRole("navigation", { name: "Main" }).locator("a[href]"));
  expect(queue.length).toBeGreaterThan(5);
  await page.getByRole("button", { name: /^Account:/ }).click();
  queue.push(...(await hrefsIn(page.getByRole("group", { name: "Account" }).locator("a[href]"))));
  await page.keyboard.press("Escape");

  const titles = new Map();
  for (let i = 0; i < queue.length; i += 1) {
    const href = queue[i];
    if (queue.indexOf(href) !== i) continue;
    const screen = href.replace(/^\/t\/[^/]+/, "");
    await test.step(screen, async () => {
      await page.goto(href);
      await expect(page.locator("main h1")).toBeVisible();
      for (const tab of await hrefsIn(page.locator("main nav a[href]"))) if (!queue.includes(tab)) queue.push(tab);
      await page.waitForLoadState("networkidle").catch(() => {});

      const heading = (await page.locator("main h1").first().textContent()).trim();
      const result = await page.evaluate(probe);

      expect(result.title, `${screen}: title names the screen`).toContain(heading);
      expect(titles.has(result.title), `${screen}: title is unique (${result.title})`).toBe(false);
      titles.set(result.title, screen);

      await expect(page.getByText("This part of the screen couldn't be shown")).toHaveCount(0);

      expect.soft(result.smallestFont, `${screen}: smallest text`).toBeGreaterThanOrEqual(11);
      expect.soft(result.commonFont, `${screen}: most common text size`).toBeGreaterThanOrEqual(13);
      expect.soft(result.lowContrast, `${screen}: text-contrast failures`).toEqual([]);
      if (MAX_INTERACTIVE[screen]) {
        expect.soft(result.interactive, `${screen}: interactive elements`).toBeLessThan(MAX_INTERACTIVE[screen]);
      }
      if (!SMALL_TARGET_EXEMPT.includes(screen)) {
        const share = result.small / Math.max(1, result.interactive);
        expect
          .soft(share, `${screen}: ${result.small}/${result.interactive} targets under 24px, e.g. ${result.smallExamples.join(" | ")}`)
          .toBeLessThan(0.05);
      }
    });
  }
});

// UX3: Ctrl+K reaches a screen in a few keys; "?" lists the shortcuts.
test("keyboard: Go to palette and shortcut list", async ({ page }) => {
  await login(page);
  await page.locator("main h1").click(); // focus the page, not a field
  await page.keyboard.press("Control+k");
  const palette = page.getByRole("dialog", { name: "Go to" });
  await expect(palette).toBeVisible();
  await page.keyboard.type("tr");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/trends/);
  await expect(palette).toHaveCount(0);

  await page.locator("main h1").click();
  await page.keyboard.press("Shift+?");
  await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toHaveCount(0);
});

// UX3 (F10, F17): the rail fits a 768px-high window without scrolling, and
// the page chrome never scrolls sideways at 1024px or at 200% zoom on a
// 1280px screen (640 CSS px). Tables may scroll inside their own box.
test("layout: rail height and narrow windows", async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 768 });
  await login(page);
  const rail = page.getByRole("navigation", { name: "Main" });
  const overflow = await rail.evaluate((el) => el.scrollHeight - el.clientHeight);
  expect(overflow, "navigation rail scrolls at 768px height").toBeLessThanOrEqual(0);

  for (const width of [1280, 1024, 640]) {
    await page.setViewportSize({ width, height: 800 });
    const sideways = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect.soft(sideways, `horizontal page scroll at ${width}px`).toBeLessThanOrEqual(0);
  }

  await page.setViewportSize({ width: 1366, height: 768 });
  await page.getByRole("button", { name: "Collapse navigation" }).click();
  await expect(page.getByRole("button", { name: "Collapse navigation" })).toHaveAttribute("aria-pressed", "true");
  const railWidth = await rail.evaluate((el) => el.getBoundingClientRect().width);
  expect(railWidth).toBeLessThanOrEqual(64);
});
