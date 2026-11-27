import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { X } from "lucide-react";
import { formatMs } from "./format";
import styles from "./QueryPicker.module.css";

const PAGE_SIZE = 25;

// The tracked-query list on Query History, as a table (UX4, F13). It used
// to be up to 200 rows with a checkbox and a Details button each: ~420 Tab
// stops and a wall of identical small buttons.
//
// Now one row per query, and the table is a single Tab stop (an ARIA grid
// with a roving focus on the query cell):
//   ↑ ↓ / Home / End / Page Up / Page Down   move between rows
//   Enter                                     show / hide that query's details
//   Space                                     add to / remove from the comparison
// A click on the query text opens its details; the checkbox adds it to the
// comparison. 25 rows at a time, "Show more" adds 25 more, and the search
// box narrows the list.
export default function QueryPicker({ queries, selected, onToggle, onClear, maxSelected, focusedQueryId, onFocus }) {
  const { t } = useTranslation("queries");
  const [search, setSearch] = useState("");
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [activeIndex, setActiveIndex] = useState(0);
  const cellRefs = useRef([]);
  const moveFocusRef = useRef(false);
  const idPrefix = useId();
  const helpId = `${idPrefix}-help`;

  const term = search.trim().toLowerCase();
  const filtered = term ? queries.filter((q) => q.query.toLowerCase().includes(term)) : queries;
  const shown = filtered.slice(0, limit);
  const active = Math.min(activeIndex, Math.max(0, shown.length - 1));

  // Focus follows the arrow keys only, never a re-render on its own.
  useEffect(() => {
    if (!moveFocusRef.current) return;
    moveFocusRef.current = false;
    cellRefs.current[active]?.focus();
  }, [active]);

  const moveTo = (index) => {
    moveFocusRef.current = true;
    setActiveIndex(index);
    if (index === active) cellRefs.current[index]?.focus();
  };

  const canAdd = (q) => selected.has(q.queryid) || selected.size < maxSelected;

  const onKeyDown = (event, index, q) => {
    const last = shown.length - 1;
    const moves = {
      ArrowDown: Math.min(index + 1, last),
      ArrowUp: Math.max(index - 1, 0),
      Home: 0,
      End: last,
      PageDown: Math.min(index + 10, last),
      PageUp: Math.max(index - 10, 0),
    };
    if (event.key in moves) {
      event.preventDefault();
      moveTo(moves[event.key]);
    } else if (event.key === "Enter") {
      event.preventDefault();
      onFocus(q.queryid);
    } else if (event.key === " ") {
      event.preventDefault();
      if (canAdd(q)) onToggle(q.queryid);
    }
  };

  return (
    <div className={styles.picker}>
      {selected.size > 0 && (
        <div className={styles.chips}>
          {[...selected].map((id) => {
            const q = queries.find((qq) => qq.queryid === id);
            const label = q ? q.query : String(id);
            return (
              <button
                key={id}
                type="button"
                className={styles.chip}
                onClick={() => onToggle(id)}
                title={t("picker.remove", { label })}
                aria-label={t("picker.remove", { label })}
              >
                <span className={styles.chipText}>{label}</span>
                <X size={13} className={styles.chipIcon} aria-hidden="true" />
              </button>
            );
          })}
          <button type="button" className="button-link" onClick={onClear}>
            {t("picker.clear")}
          </button>
        </div>
      )}

      <input
        type="search"
        value={search}
        onChange={(e) => {
          setSearch(e.target.value);
          setLimit(PAGE_SIZE);
          setActiveIndex(0);
        }}
        aria-label={t("picker.searchLabel")}
        placeholder={t("picker.searchPlaceholder", { count: queries.length })}
      />

      {filtered.length === 0 ? (
        <p className={styles.noMatch}>{t("picker.noMatch")}</p>
      ) : (
        <div className={styles.scroll}>
          <table
            role="grid"
            className={styles.table}
            aria-label={t("picker.listLabel")}
            aria-describedby={helpId}
            aria-rowcount={filtered.length + 1}
          >
            <thead>
              <tr>
                <th scope="col" className={styles.checkCol}>
                  <span className="sr-only">{t("picker.compareColumn")}</span>
                </th>
                <th scope="col">{t("picker.queryColumn")}</th>
                <th scope="col" className={styles.num}>
                  {t("picker.callsColumn")}
                </th>
                <th scope="col" className={styles.num}>
                  {t("picker.meanColumn")}
                </th>
              </tr>
            </thead>
            <tbody>
              {shown.map((q, index) => {
                const inComparison = selected.has(q.queryid);
                const isFocused = focusedQueryId === q.queryid;
                const rowClass = [styles.row, inComparison && styles.rowSelected, isFocused && styles.rowFocused]
                  .filter(Boolean)
                  .join(" ");
                return (
                  <tr key={q.queryid} className={rowClass} aria-rowindex={index + 2} aria-selected={isFocused}>
                    <td className={styles.checkCol}>
                      {/* Mouse target (the whole cell); keyboard users press
                          Space on the row. */}
                      <label className={styles.checkLabel}>
                        <input
                          type="checkbox"
                          tabIndex={-1}
                          checked={inComparison}
                          disabled={!canAdd(q)}
                          onChange={() => onToggle(q.queryid)}
                          className={styles.checkbox}
                        />
                        <span className="sr-only">{t("picker.compare", { label: q.query })}</span>
                      </label>
                    </td>
                    {/* The row's single focus stop. */}
                    <td
                      role="gridcell"
                      ref={(el) => {
                        cellRefs.current[index] = el;
                      }}
                      tabIndex={index === active ? 0 : -1}
                      className={styles.queryCell}
                      title={q.query}
                      onClick={() => {
                        setActiveIndex(index);
                        onFocus(q.queryid);
                      }}
                      onFocus={() => index !== active && setActiveIndex(index)}
                      onKeyDown={(event) => onKeyDown(event, index, q)}
                    >
                      <span className={styles.queryText}>{q.query}</span>
                      {isFocused && <span className="sr-only">, {t("picker.detailsShown")}</span>}
                      {inComparison && <span className="sr-only">, {t("picker.inComparison")}</span>}
                    </td>
                    <td className={styles.num}>{q.calls.toLocaleString()}</td>
                    <td className={styles.num}>{formatMs(q.mean_exec_ms)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      <div className={styles.footer}>
        {filtered.length > shown.length && (
          <button
            type="button"
            className="button-secondary button-sm"
            onClick={() => setLimit((n) => n + PAGE_SIZE)}
          >
            {t("picker.showMore", { shown: shown.length, total: filtered.length })}
          </button>
        )}
        <p id={helpId} className={styles.hint}>
          {t("picker.keysHint", { max: maxSelected })}
        </p>
      </div>
    </div>
  );
}
