import { useTranslation } from "react-i18next";
import styles from "./ScreenHeader.module.css";
import { SegmentedControl } from "./components";
import UserMenu from "./UserMenu";

// Screen title + subtitle on the left; on the right at most three controls
// (UX2): the Simple/Advanced toggle where a screen has both views, the
// database switcher, and the account menu (language, theme, density,
// change password, log out).
export default function ScreenHeader({ title, subtitle, mode, onModeChange, targetSwitcher }) {
  const { t } = useTranslation();
  const modeOptions = [
    { value: "simple", label: t("header.simple") },
    { value: "advanced", label: t("header.advanced") },
  ];
  return (
    <header className={styles.header}>
      <div className={styles.titles}>
        <h1 className={styles.title}>{title}</h1>
        {subtitle && <p className={styles.subtitle}>{subtitle}</p>}
      </div>

      <div className={styles.controls}>
        {onModeChange && (
          <SegmentedControl label={t("header.detailLevel")} options={modeOptions} value={mode} onChange={onModeChange} />
        )}
        {targetSwitcher}
        <UserMenu />
      </div>
    </header>
  );
}
