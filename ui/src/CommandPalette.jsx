import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Database, Keyboard, Search, SlidersHorizontal, SunMoon, Table2, TextSearch } from "lucide-react";
import styles from "./CommandPalette.module.css";
import { api } from "./api";
import { Dialog } from "./components";
import { roleAtLeast, useCurrentUser } from "./CurrentUser";
import { targetKey } from "./queryClient";
import { SCREENS, screenAvailable, screenPath } from "./routes";
import { useTheme } from "./theme";

// UX3 (F10, F19): "Go to" — Ctrl+K (⌘K on a Mac) from anywhere, a few
// letters, Enter. Finds screens (also by their section: "history" finds
// Trends), databases, the selected database's tables and tracked queries,
// and a few actions. Matching favours a label that starts with what was
// typed, then a word that does, then initials ("qh" → Query History), then
// anywhere in the text.
//
// The global keys live in useGlobalShortcuts below: Ctrl/⌘+K and "?".
// Ctrl+K is the browser's "search the web" shortcut; inside DbButler it
// opens this instead, as GitHub, Slack and most web tools do. "?" never
// fires while typing in a field.

const MAX_RESULTS = 60;

export const isMac = () => typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform ?? "");
export const paletteKeys = () => (isMac() ? "⌘ K" : "Ctrl K");

function isTyping(element) {
  if (!element) return false;
  const tag = element.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || element.isContentEditable;
}

// Ctrl/⌘+K toggles the palette (unless another dialog is open); "?" opens
// the shortcut list when focus isn't in a field.
export function useGlobalShortcuts({ paletteOpen, setPaletteOpen, setShortcutsOpen }) {
  useEffect(() => {
    const onKeyDown = (event) => {
      const otherDialogOpen = () => Boolean(document.querySelector("dialog[open]"));
      if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "k") {
        if (paletteOpen) {
          event.preventDefault();
          setPaletteOpen(false);
        } else if (!otherDialogOpen()) {
          event.preventDefault();
          setPaletteOpen(true);
        }
        return;
      }
      if (event.key === "?" && !event.ctrlKey && !event.metaKey && !event.altKey && !isTyping(event.target)) {
        if (otherDialogOpen()) return;
        event.preventDefault();
        setShortcutsOpen(true);
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [paletteOpen, setPaletteOpen, setShortcutsOpen]);
}

// 0 = no match. Higher is better.
function score(item, term) {
  const label = item.label.toLowerCase();
  if (label.startsWith(term)) return 5;
  const words = label.split(/[\s._/()-]+/).filter(Boolean);
  if (words.some((w) => w.startsWith(term))) return 4;
  const initials = words.map((w) => w[0]).join("");
  if (term.length > 1 && initials.startsWith(term.replace(/\s+/g, ""))) return 3;
  const haystack = `${label} ${item.keywords ?? ""}`.toLowerCase();
  const parts = term.split(/\s+/).filter(Boolean);
  if (parts.every((p) => haystack.includes(p))) return item.keywords && !label.includes(parts[0]) ? 1 : 2;
  return 0;
}

export default function CommandPalette({ onClose, targets, activeTarget, connected, onSelectTarget, mode, setMode, onShowShortcuts }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const session = useCurrentUser();
  const { theme, setTheme } = useTheme();
  const inputRef = useRef(null);
  const listRef = useRef(null);
  const listId = useId();
  const [term, setTerm] = useState("");
  const [active, setActive] = useState(0);
  const targetId = activeTarget?.id;

  // Only once something is typed, and only for the selected database: the
  // same requests (and cache) as Table Health and Query History.
  const searching = term.trim().length > 0;
  const tablesQuery = useQuery({
    queryKey: targetKey(targetId, "table-health", "tables"),
    queryFn: ({ signal }) => api.getTableHealth(targetId, { signal }),
    enabled: connected && searching,
    staleTime: 60_000,
  });
  const queriesQuery = useQuery({
    queryKey: targetKey(targetId, "query-history-summary"),
    queryFn: ({ signal }) => api.getQueryHistorySummary(targetId, { signal }),
    // Collected history: available while the database can't be reached too.
    enabled: Boolean(targetId) && searching,
    staleTime: 60_000,
  });

  const items = useMemo(() => {
    const role = session?.user?.role;
    const list = [];
    for (const screen of SCREENS) {
      if (screen.role && !roleAtLeast(role, screen.role)) continue;
      if (!screenAvailable(screen, activeTarget)) continue;
      list.push({
        id: `screen:${screen.key}`,
        kind: t("palette.groupScreens"),
        icon: screen.icon,
        label: t(`screens.${screen.key}`),
        keywords: [screen.label, screen.section && t(`sections.${screen.section}`)].filter(Boolean).join(" "),
        run: () => navigate(screenPath(screen.key, targetId)),
      });
    }
    for (const target of targets) {
      if (target.id === targetId) continue;
      list.push({
        id: `db:${target.id}`,
        kind: t("palette.groupDatabases"),
        icon: Database,
        label: target.name,
        keywords: target.dbname,
        run: () => onSelectTarget(target.id),
      });
    }
    const otherMode = mode === "simple" ? "advanced" : "simple";
    const dark =
      theme === "dark" ||
      (theme === "system" && typeof matchMedia !== "undefined" && matchMedia("(prefers-color-scheme: dark)").matches);
    list.push(
      {
        id: "action:mode",
        kind: t("palette.groupActions"),
        icon: SlidersHorizontal,
        label: t("palette.toggleMode", { mode: t(`header.${otherMode}`) }),
        keywords: t("header.detailLevel"),
        run: () => setMode(otherMode),
      },
      {
        id: "action:theme",
        kind: t("palette.groupActions"),
        icon: SunMoon,
        label: t("palette.toggleTheme", { theme: dark ? t("palette.themeLight") : t("palette.themeDark") }),
        keywords: t("header.theme"),
        run: () => setTheme(dark ? "light" : "dark"),
      },
      {
        id: "action:shortcuts",
        kind: t("palette.groupActions"),
        icon: Keyboard,
        label: t("palette.showShortcuts"),
        run: onShowShortcuts,
      }
    );
    for (const table of tablesQuery.data?.tables ?? []) {
      const name = `${table.schema_name}.${table.table_name}`;
      list.push({
        id: `table:${name}`,
        kind: t("palette.groupTables"),
        icon: Table2,
        label: name,
        keywords: table.table_name,
        run: () => navigate(screenPath("table-health", targetId, null, { table: name })),
      });
    }
    for (const query of queriesQuery.data?.queries ?? []) {
      list.push({
        id: `query:${query.queryid}`,
        kind: t("palette.groupQueries"),
        icon: TextSearch,
        label: query.query.replace(/\s+/g, " ").slice(0, 120),
        run: () => navigate(screenPath("query-history", targetId, null, { focus: query.queryid })),
      });
    }
    return list;
  }, [session, activeTarget, targets, targetId, mode, theme, tablesQuery.data, queriesQuery.data, t, navigate, onSelectTarget, setMode, setTheme, onShowShortcuts]);

  const results = useMemo(() => {
    const needle = term.trim().toLowerCase();
    if (!needle) return items.filter((i) => !i.id.startsWith("table:") && !i.id.startsWith("query:"));
    return items
      .map((item, index) => ({ item, index, score: score(item, needle) }))
      .filter((r) => r.score > 0)
      .sort((a, b) => b.score - a.score || a.index - b.index)
      .slice(0, MAX_RESULTS)
      .map((r) => r.item);
  }, [items, term]);

  const activeIndex = Math.min(active, Math.max(0, results.length - 1));
  const activeItem = results[activeIndex];

  useEffect(() => {
    listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, results]);

  const choose = (item) => {
    if (!item) return;
    onClose();
    item.run();
  };

  const onKeyDown = (event) => {
    const last = results.length - 1;
    const moves = {
      ArrowDown: Math.min(activeIndex + 1, last),
      ArrowUp: Math.max(activeIndex - 1, 0),
      Home: 0,
      End: last,
      PageDown: Math.min(activeIndex + 8, last),
      PageUp: Math.max(activeIndex - 8, 0),
    };
    if (event.key in moves && results.length > 0) {
      // Home/End keep their text-editing meaning while there is text.
      if ((event.key === "Home" || event.key === "End") && term) return;
      event.preventDefault();
      setActive(moves[event.key]);
    } else if (event.key === "Enter") {
      event.preventDefault();
      choose(activeItem);
    }
  };

  const optionId = (item) => `${listId}-${item.id.replace(/[^A-Za-z0-9_-]/g, "_")}`;
  const loading = searching && (tablesQuery.isFetching || queriesQuery.isFetching);

  return (
    <Dialog open onClose={onClose} title={t("palette.title")} initialFocusRef={inputRef} className={styles.dialog}>
      <div className={styles.search}>
        <Search size={16} aria-hidden="true" className={styles.searchIcon} />
        <input
          ref={inputRef}
          type="text"
          role="combobox"
          aria-label={t("palette.inputLabel")}
          aria-expanded="true"
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={activeItem ? optionId(activeItem) : undefined}
          placeholder={t("palette.placeholder")}
          className={styles.input}
          value={term}
          onChange={(event) => {
            setTerm(event.target.value);
            setActive(0);
          }}
          onKeyDown={onKeyDown}
          autoComplete="off"
          spellCheck={false}
        />
      </div>

      <ul ref={listRef} id={listId} role="listbox" aria-label={t("palette.title")} className={styles.list}>
        {results.map((item, index) => (
          // Options are picked with the mouse here; the keyboard drives them
          // from the input (aria-activedescendant), as a combobox does.
          // eslint-disable-next-line jsx-a11y/click-events-have-key-events
          <li
            key={item.id}
            id={optionId(item)}
            role="option"
            aria-selected={index === activeIndex}
            tabIndex={-1}
            className={styles.option}
            onMouseMove={() => index !== activeIndex && setActive(index)}
            onClick={() => choose(item)}
          >
            <item.icon size={15} aria-hidden="true" className={styles.optionIcon} />
            <span className={styles.optionLabel}>{item.label}</span>
            <span className={styles.kind}>{item.kind}</span>
          </li>
        ))}
      </ul>

      {results.length === 0 && <p className={styles.empty}>{t("palette.empty", { term: term.trim() })}</p>}
      <p className={styles.hint} aria-live="polite">
        {loading ? t("actions.loading") : t("palette.hint")}
      </p>
    </Dialog>
  );
}

// The "?" overlay: every shortcut, in one short list.
export function ShortcutsDialog({ onClose }) {
  const { t } = useTranslation();
  const rows = [
    [paletteKeys(), t("shortcuts.palette")],
    ["?", t("shortcuts.help")],
    ["Esc", t("shortcuts.close")],
    ["Tab", t("shortcuts.skip")],
    ["← → ↑ ↓", t("shortcuts.arrows")],
  ];
  return (
    <Dialog open onClose={onClose} title={t("shortcuts.title")} size="sm">
      <dl className={styles.shortcuts}>
        {rows.map(([keys, text]) => (
          <div key={keys} className={styles.shortcutRow}>
            <dt>
              {keys.split(" ").map((key) => (
                <kbd key={key} className={styles.kbd}>
                  {key}
                </kbd>
              ))}
            </dt>
            <dd>{text}</dd>
          </div>
        ))}
      </dl>
      <p className={styles.hint}>{t("shortcuts.note", { palette: paletteKeys() })}</p>
    </Dialog>
  );
}
