import i18n from "../i18n";
import { useEffect, useRef } from "react";
import { useThemeSnapshot } from "../cssColors";
import styles from "./PlanViewer.module.css";

// The page's origin is opaque inside the sandbox ("null"), so it learns
// ours from the fragment — it only talks to this origin.
const VIEWER_URL = `${import.meta.env.BASE_URL}plan-viewer.html#parent=${encodeURIComponent(window.location.origin)}`;

function effectiveTheme() {
  const pinned = document.documentElement.getAttribute("data-theme");
  if (pinned === "light" || pinned === "dark") return pinned;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

// pev2 (Dalibo's plan visualiser) in an iframe — see src/planViewer/main.js
// for why it lives on its own page. `plan` is EXPLAIN output as a string
// (text format, or FORMAT JSON serialized). The plan is (re)sent whenever
// the page says it's ready and whenever plan, query or theme change.
//
// sandbox="allow-scripts" (security audit 2026-11-25, M5): pev2 renders parts
// of the plan as HTML, and plans come from the monitored databases. Without
// allow-same-origin the page gets an opaque origin, so a script that ever
// slipped through couldn't use the session cookie, call the API or touch
// the app. Messages to it therefore go to "*" (an opaque origin can't be
// named), and replies are accepted only from this iframe's window with
// origin "null".
export default function PlanViewerFrame({ plan, query, title = i18n.t("common:planViewer.title") }) {
  const frameRef = useRef(null);
  const latestRef = useRef({ plan, query });
  const themeSnapshot = useThemeSnapshot();

  useEffect(() => {
    latestRef.current = { plan, query };
  });

  useEffect(() => {
    const post = () => {
      const { plan: currentPlan, query: currentQuery } = latestRef.current;
      frameRef.current?.contentWindow?.postMessage(
        { type: "dbbutler:plan", plan: currentPlan, query: currentQuery ?? "", theme: effectiveTheme() },
        "*"
      );
    };
    const onMessage = (event) => {
      if (event.origin !== "null" || event.source !== frameRef.current?.contentWindow) return;
      if (event.data?.type === "dbbutler:plan-viewer-ready") post();
    };
    window.addEventListener("message", onMessage);
    // Already loaded (plan or theme changed while open): send it now too.
    post();
    return () => window.removeEventListener("message", onMessage);
  }, [plan, query, themeSnapshot]);

  return <iframe ref={frameRef} src={VIEWER_URL} title={title} className={styles.frame} sandbox="allow-scripts" />;
}
