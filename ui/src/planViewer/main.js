// The plan viewer page (plan-viewer.html): Dalibo's pev2 on its own, inside
// an iframe opened by components/PlanViewerFrame.jsx. pev2 is a Vue
// component that needs Bootstrap's global CSS — isolating it here keeps both
// out of the React app, and the page is only fetched when a plan is opened.
//
// The iframe is sandboxed (allow-scripts only, security audit 2026-11-25,
// M5): this page runs with an opaque origin, so even if a plan from a
// monitored database ever got script into pev2's HTML rendering, that
// script couldn't reach DbButler's cookies, API or the app's DOM.
//
// Protocol (postMessage, between this page and its parent window only):
//   page   -> parent  { type: "dbbutler:plan-viewer-ready" }
//   parent -> page    { type: "dbbutler:plan", plan, query, theme }
// `plan` is a string: EXPLAIN text output or EXPLAIN (FORMAT JSON) text.
// This page's own origin is "null", so the parent passes its origin in the
// URL fragment (#parent=<origin>); messages are only taken from, and only
// sent to, that origin and the parent window.
import "./storageShim.js";
import { createApp, h, reactive } from "vue";
import { Plan } from "pev2";
import "bootstrap/dist/css/bootstrap.min.css";
import "pev2/dist/pev2.css";
import "./planViewer.css";

const parentOrigin = new URLSearchParams(window.location.hash.slice(1)).get("parent");

const state = reactive({ plan: null, query: "", version: 0 });

createApp({
  render: () =>
    state.plan
      ? h(Plan, { key: state.version, planSource: state.plan, planQuery: state.query })
      : h("p", { class: "p-3 text-body-secondary" }, "Waiting for a plan…"),
}).mount("#app");

window.addEventListener("message", (event) => {
  if (!parentOrigin || event.origin !== parentOrigin || event.source !== window.parent) return;
  const { type, plan, query, theme } = event.data ?? {};
  if (type !== "dbbutler:plan" || typeof plan !== "string") return;
  // Bootstrap 5.3 colour modes follow data-bs-theme.
  document.documentElement.setAttribute("data-bs-theme", theme === "dark" ? "dark" : "light");
  state.plan = plan;
  state.query = typeof query === "string" ? query : "";
  state.version += 1;
});

if (parentOrigin) window.parent.postMessage({ type: "dbbutler:plan-viewer-ready" }, parentOrigin);
