import { useCallback, useRef, useState } from "react";

// Shared drag-to-zoom + hover state for the app's hand-rolled SVG time-series
// charts (TrendChart, MultiTrendChart). Each chart keeps its own W/H/padding
// layout and xAt/yAt scales — this hook tracks the zoomed time domain, the
// zoomed value domain, and the cursor's position in local SVG coordinates,
// so the chart can render its own crosshair/selection box/tooltip on top of
// whatever it already draws.
//
// Zoom is a box on both axes. A drag that is nearly flat zooms time only
// (the y scale keeps fitting the data), a nearly vertical one zooms values
// only — so the old "drag across to zoom a time range" gesture still works.
//
// The drag holds pointer capture, so leaving the chart mid-drag doesn't
// cancel it: the box clamps to the plot edge and the zoom applies wherever
// the button is released.
//
// All-client-side: zoom re-slices the points already loaded in the browser
// rather than re-fetching a narrower range from the server.

// Below this many screen pixels a drag's axis counts as "not dragged".
const SNAP_PX = 12;
// A drag shorter than this on both axes is a click, not a zoom.
const CLICK_PX = 4;

export function useTimeChartInteraction({ fullMin, fullMax, width, padLeft, padRight, padTop, bottomY }) {
  const svgRef = useRef(null);
  const [xDomain, setXDomain] = useState(null); // [min, max] epoch ms, or null = full range
  const [yDomain, setYDomain] = useState(null); // [min, max] value, or null = fit to data
  const [dragStart, setDragStart] = useState(null); // { x, y, pointerId, scale } local SVG coords
  const [pointer, setPointer] = useState(null); // { x, y } local SVG coords

  const min = xDomain ? xDomain[0] : fullMin;
  const max = xDomain ? xDomain[1] : fullMax;
  const plotWidth = width - padLeft - padRight;
  const plotHeight = bottomY - padTop;
  const right = width - padRight;

  const clientToLocal = useCallback(
    (clientX, clientY) => {
      const rect = svgRef.current.getBoundingClientRect();
      if (rect.width === 0) return { x: padLeft, y: padTop, scale: 1, inside: false };
      // The SVG scales uniformly (width: 100%, height: auto).
      const scale = rect.width / width;
      const x = (clientX - rect.left) / scale;
      const y = (clientY - rect.top) / scale;
      return {
        x: Math.min(Math.max(x, padLeft), right),
        y: Math.min(Math.max(y, padTop), bottomY),
        scale,
        inside: clientX >= rect.left && clientX <= rect.right && clientY >= rect.top && clientY <= rect.bottom,
      };
    },
    [width, padLeft, padTop, right, bottomY]
  );

  const localToTime = (x) => min + ((x - padLeft) / plotWidth) * (max - min);

  // Which axes the current drag zooms, from its size in screen pixels.
  const dragMode = (start, end) => {
    const dx = Math.abs(end.x - start.x) * start.scale;
    const dy = Math.abs(end.y - start.y) * start.scale;
    if (dx < CLICK_PX && dy < CLICK_PX) return null;
    if (dy < SNAP_PX) return dx < CLICK_PX ? null : "x";
    if (dx < SNAP_PX) return "y";
    return "xy";
  };

  const isDragging = dragStart != null;
  const mode = isDragging && pointer ? dragMode(dragStart, pointer) : null;

  let dragBox = null;
  if (mode) {
    const zoomX = mode !== "y";
    const zoomY = mode !== "x";
    dragBox = {
      x1: zoomX ? Math.min(dragStart.x, pointer.x) : padLeft,
      x2: zoomX ? Math.max(dragStart.x, pointer.x) : right,
      y1: zoomY ? Math.min(dragStart.y, pointer.y) : padTop,
      y2: zoomY ? Math.max(dragStart.y, pointer.y) : bottomY,
    };
  }

  const resetZoom = () => {
    setXDomain(null);
    setYDomain(null);
  };

  // The y scale depends on the visible (x-zoomed) data, which the chart only
  // knows after this hook has run — so the chart passes its fitted range in
  // here and gets back the range to draw with plus handlers that convert a
  // dragged box using that same scale.
  const withYScale = (autoYMin, autoYMax) => {
    const yMin = yDomain ? yDomain[0] : autoYMin;
    const yMax = yDomain ? yDomain[1] : autoYMax;
    const localToValue = (y) => yMin + ((bottomY - y) / plotHeight) * (yMax - yMin);

    const finishDrag = (end) => {
      const m = dragMode(dragStart, end);
      if (m !== "y" && m != null) {
        const t1 = localToTime(dragStart.x);
        const t2 = localToTime(end.x);
        setXDomain([Math.min(t1, t2), Math.max(t1, t2)]);
      }
      if (m === "y" || m === "xy") {
        const v1 = localToValue(dragStart.y);
        const v2 = localToValue(end.y);
        setYDomain([Math.min(v1, v2), Math.max(v1, v2)]);
      }
    };

    const handlers = {
      onPointerDown: (e) => {
        if (e.button !== 0) return;
        const p = clientToLocal(e.clientX, e.clientY);
        e.currentTarget.setPointerCapture?.(e.pointerId);
        setDragStart({ x: p.x, y: p.y, pointerId: e.pointerId, scale: p.scale });
        setPointer({ x: p.x, y: p.y });
      },
      onPointerMove: (e) => {
        const p = clientToLocal(e.clientX, e.clientY);
        setPointer({ x: p.x, y: p.y });
      },
      onPointerUp: (e) => {
        if (dragStart && e.pointerId === dragStart.pointerId) {
          const end = clientToLocal(e.clientX, e.clientY);
          finishDrag(end);
          setDragStart(null);
          // Released outside the chart: no hover crosshair left behind.
          if (!end.inside) setPointer(null);
        }
      },
      onPointerCancel: () => {
        setDragStart(null);
        setPointer(null);
      },
      // While a drag holds capture, leave only fires once it's released.
      onPointerLeave: () => {
        if (!dragStart) setPointer(null);
      },
      onLostPointerCapture: () => setDragStart(null),
      onDoubleClick: resetZoom,
    };

    return { yMin, yMax, handlers };
  };

  const hoverX = !isDragging && pointer ? pointer.x : null;

  return {
    svgRef,
    min,
    max,
    isZoomed: xDomain != null || yDomain != null,
    isYZoomed: yDomain != null,
    resetZoom,
    isDragging,
    dragBox,
    hoverX,
    hoverT: hoverX != null ? localToTime(hoverX) : null,
    withYScale,
  };
}

// Nearest point to time `t` (epoch ms) in a points array — used to snap the
// hover crosshair/tooltip to an actual sample instead of an interpolated one.
export function findNearestPoint(points, t) {
  let nearest = null;
  let bestDiff = Infinity;
  for (const p of points) {
    const diff = Math.abs(new Date(p.ts).getTime() - t);
    if (diff < bestDiff) {
      bestDiff = diff;
      nearest = p;
    }
  }
  return nearest;
}
