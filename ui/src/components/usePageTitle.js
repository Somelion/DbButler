import { useEffect } from "react";

const APP_NAME = "DbButler";

// Sets the browser tab title, e.g. "Dashboard · nes2 — DbButler", so tabs
// can be told apart and screen readers announce the new page on navigation
// (WCAG 2.4.2). Parts that are empty are left out.
export function usePageTitle(...parts) {
  const title = [parts.filter(Boolean).join(" · "), APP_NAME].filter(Boolean).join(" — ");
  useEffect(() => {
    document.title = title;
  }, [title]);
}
