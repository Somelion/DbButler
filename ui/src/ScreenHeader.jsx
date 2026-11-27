import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import styles from "./ScreenHeader.module.css";
import { SegmentedControl } from "./components";
import UserMenu from "./UserMenu";

// Screen title + subtitle on the left; on the right at most three controls
// (UX2) plus a warning badge when there is one (UX3):
//   - Simple/Advanced, only on screens that have both views. It is the same
//     global setting as in the account menu (UX3, F9), and says so.
//   - `notice`: e.g. the compact superuser badge (SuperuserBadge.jsx)
//   - the database switcher
//   - the account menu (detail level, setup screens, language, theme,
//     density, shortcuts, change password, log out)
export default function ScreenHeader({
  title,
  subtitle,
  mode,
  onModeChange,
  screenHasModes,
  notice,
  targetSwitcher,
  onShowShortcuts,
  focusKey,
}) {
  const { t } = useTranslation();

  // UX4 (keyboard / screen reader): after moving to another screen or
  // database, focus goes to the new page's heading, so a screen reader
  // reads where you are and Tab continues from the top of the page. Not on
  // the first load, and not for changes inside a screen (sort, filters,
  // time range), which keep `focusKey` the same.
  const titleRef = useRef(null);
  const lastFocusKey = useRef(focusKey);
  useEffect(() => {
    if (lastFocusKey.current === focusKey) return;
    lastFocusKey.current = focusKey;
    titleRef.current?.focus({ preventScroll: true });
  }, [focusKey]);
  const modeOptions = [
    { value: "simple", label: t("header.simple") },
    { value: "advanced", label: t("header.advanced") },
  ];
  return (
    <header className={styles.header}>
      <div className={styles.titles}>
        <h1 ref={titleRef} tabIndex={-1} className={styles.title}>
          {title}
        </h1>
        {subtitle && <p className={styles.subtitle}>{subtitle}</p>}
      </div>

      <div className={styles.controls}>
        {screenHasModes && (
          <span title={t("header.detailAll")}>
            <SegmentedControl label={t("header.detailLevel")} options={modeOptions} value={mode} onChange={onModeChange} />
          </span>
        )}
        {notice}
        {targetSwitcher}
        <UserMenu
          mode={mode}
          onModeChange={onModeChange}
          screenHasModes={screenHasModes}
          onShowShortcuts={onShowShortcuts}
        />
      </div>
    </header>
  );
}
