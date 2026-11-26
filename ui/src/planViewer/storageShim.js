// The plan viewer runs in a sandboxed iframe with an opaque origin
// (components/PlanViewerFrame.jsx, security audit 2026-11-25, M5), where
// touching window.localStorage throws a SecurityError. pev2 reads and
// writes its view options there without a try/catch, so it would fail to
// render. This module is imported before pev2 (see main.js) and, only when
// storage is unavailable, puts an in-memory Storage in its place: pev2's
// view options then last as long as the open plan instead of being kept.
function memoryStorage() {
  const items = new Map();
  return {
    get length() {
      return items.size;
    },
    key: (index) => Array.from(items.keys())[index] ?? null,
    getItem: (key) => (items.has(String(key)) ? items.get(String(key)) : null),
    setItem: (key, value) => {
      items.set(String(key), String(value));
    },
    removeItem: (key) => {
      items.delete(String(key));
    },
    clear: () => items.clear(),
  };
}

function isAvailable(name) {
  try {
    return window[name] != null;
  } catch {
    return false;
  }
}

for (const name of ["localStorage", "sessionStorage"]) {
  if (!isAvailable(name)) {
    try {
      Object.defineProperty(window, name, { value: memoryStorage(), configurable: true });
    } catch {
      // Nothing more to do: pev2 then fails as it would have without this.
    }
  }
}
