import { expect, test } from "@playwright/test";

// UX smoke test (UX2). Read-only: it logs in, follows every link in the
// navigation rail and measures each screen — it never clicks an action.
//
// Per screen:
//   - the browser tab title is screen-specific (UX1, WCAG 2.4.2)
//   - no error-boundary fallback is showing (UX1)
//   - the UX probe thresholds from docs/ux_review/UX_AUDIT_REPORT.md:
//       smallest text ≥ 11px, most common text size ≥ 13px,
//       < 5% of interactive elements under 24px, 0 text-contrast failures
// Threshold misses are soft assertions, so one run reports every screen.
// Query History is exempt from the target-size threshold until UX4 (F13).

const USER = process.env.DBBUTLER_USER;
const PASSWORD = process.env.DBBUTLER_PASSWORD;
const SMALL_TARGET_EXEMPT = ["/query-history"];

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

test("every screen: title, no crash, UX thresholds", async ({ page }) => {
  // English UI and the default (comfortable) density, whatever the browser says.
  await page.addInitScript(() => {
    try {
      localStorage.setItem("dbbutler.language", "en");
      localStorage.removeItem("dbbutler.density");
    } catch {
      /* storage blocked */
    }
  });

  await page.goto("/");
  await page.getByLabel("Username").fill(USER);
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("navigation", { name: /./ })).toBeVisible();

  const hrefs = await page.locator("nav a[href]").evaluateAll((links) => links.map((a) => a.getAttribute("href")));
  expect(hrefs.length).toBeGreaterThan(5);

  const titles = new Map();
  for (const href of hrefs) {
    const screen = href.replace(/^\/t\/[^/]+/, "");
    await test.step(screen, async () => {
      await page.locator(`nav a[href="${href}"]`).click();
      await expect(page).toHaveURL(new RegExp(`${href.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
      await expect(page.locator("main h1")).toBeVisible();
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
      if (!SMALL_TARGET_EXEMPT.includes(screen)) {
        const share = result.small / Math.max(1, result.interactive);
        expect
          .soft(share, `${screen}: ${result.small}/${result.interactive} targets under 24px, e.g. ${result.smallExamples.join(" | ")}`)
          .toBeLessThan(0.05);
      }
    });
  }
});
