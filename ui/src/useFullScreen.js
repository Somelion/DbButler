import { useEffect, useRef, useState } from "react";

// Full screen for part of the page: `on` is the caller's cue to lay that
// part out over the whole window, and the browser goes full screen too when
// it allows it. Esc, the caller's exit button, or leaving browser full
// screen returns to the normal page.
//
// `targetRef` picks what the browser makes full screen: the whole page by
// default (Workload Map keeps its own overlay layout), or one element (a
// chart). An element in browser full screen sits above everything else,
// including a modal <dialog> it lives in (Query detail's charts).
export function useFullScreen(targetRef = null) {
  const [on, setOn] = useState(false);
  const usedBrowserFullScreen = useRef(false);

  const enter = () => {
    setOn(true);
    // Must be called from the click itself; a refusal (iframe, policy)
    // just leaves the in-page full screen.
    const target = targetRef?.current ?? document.documentElement;
    const request = target.requestFullscreen?.();
    if (request) {
      request.then(() => (usedBrowserFullScreen.current = true)).catch(() => {});
    }
  };

  const exit = () => {
    setOn(false);
    if (document.fullscreenElement) document.exitFullscreen?.().catch(() => {});
    usedBrowserFullScreen.current = false;
  };

  useEffect(() => {
    if (!on) return undefined;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const onKey = (event) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        // Inside a modal <dialog>, Esc would also close the dialog.
        if (targetRef?.current?.closest("dialog[open]")) event.preventDefault();
        setOn(false);
      }
    };
    // Esc in browser full screen never reaches the page as a keydown; the
    // browser leaves full screen, and this follows it.
    const onFullScreenChange = () => {
      if (!document.fullscreenElement && usedBrowserFullScreen.current) {
        usedBrowserFullScreen.current = false;
        setOn(false);
      }
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("fullscreenchange", onFullScreenChange);
    return () => {
      document.body.style.overflow = previousOverflow;
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("fullscreenchange", onFullScreenChange);
    };
  }, [on, targetRef]);

  // Leaving the screen while in full screen: give the browser window back.
  useEffect(
    () => () => {
      if (usedBrowserFullScreen.current && document.fullscreenElement) document.exitFullscreen?.().catch(() => {});
    },
    []
  );

  return { on, enter, exit };
}

// Size in CSS pixels of `element`, tracked while `enabled` (null otherwise,
// or before the first measurement). The charts use it in full screen to
// draw at the window's own size instead of scaling up their small default
// layout. Takes the element itself (from a callback ref kept in state), so
// an element that mounts later is still picked up.
export function useElementSize(element, enabled) {
  const [size, setSize] = useState(null);

  useEffect(() => {
    if (!enabled || !element || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      setSize(width > 0 && height > 0 ? { width: Math.round(width), height: Math.round(height) } : null);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [element, enabled]);

  return enabled ? size : null;
}
