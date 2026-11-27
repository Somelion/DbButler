import { Link } from "react-router";
import { useTranslation } from "react-i18next";
import { ChevronDown, CircleUser, KeyRound, Keyboard, LogOut, Monitor, Moon, Sun } from "lucide-react";
import styles from "./UserMenu.module.css";
import { Popover, SegmentedControl, popoverStyles } from "./components";
import { roleAtLeast, useCurrentUser } from "./CurrentUser";
import { LANGUAGES, setLanguage } from "./i18n";
import { SCREENS, screenPath } from "./routes";
import { useTheme } from "./theme";

const LANGUAGE_OPTIONS = LANGUAGES.map((l) => ({ value: l.code, label: l.label, ariaLabel: l.name }));
const SETUP_SCREENS = SCREENS.filter((s) => s.group === "configure");

// The account menu at the right end of the top bar (UX2): who you are, the
// preferences (detail level, language, theme, density) and the account
// actions (change password, log out).
//
// UX3: Detail level (Simple/Advanced) is here as the one global setting,
// with a note when the current screen has no simple view; the header keeps
// a shortcut to it only on screens where it changes something. The
// Configure screens (Connections, Settings, Users, Audit log) moved here
// from the navigation rail, under "Setup".
export default function UserMenu({ mode, onModeChange, screenHasModes, onShowShortcuts }) {
  const { t, i18n } = useTranslation();
  const session = useCurrentUser();
  const { theme, setTheme, density, setDensity } = useTheme();
  const user = session?.user;
  const modeOptions = [
    { value: "simple", label: t("header.simple") },
    { value: "advanced", label: t("header.advanced") },
  ];
  const setupScreens = SETUP_SCREENS.filter((s) => !s.role || roleAtLeast(user?.role, s.role));

  const themeOptions = [
    { value: "system", label: <Monitor size={14} aria-hidden="true" />, ariaLabel: t("header.themeSystem") },
    { value: "light", label: <Sun size={14} aria-hidden="true" />, ariaLabel: t("header.themeLight") },
    { value: "dark", label: <Moon size={14} aria-hidden="true" />, ariaLabel: t("header.themeDark") },
  ];
  const densityOptions = [
    { value: "comfortable", label: t("header.densityComfortable") },
    { value: "compact", label: t("header.densityCompact") },
  ];

  const name = user?.username ?? t("header.account");

  return (
    <Popover
      ariaLabel={t("header.accountAria", { name })}
      panelLabel={t("header.account")}
      buttonClassName={styles.trigger}
      panelClassName={styles.panel}
      label={
        <>
          <CircleUser size={16} aria-hidden="true" />
          <span className={styles.triggerName}>{name}</span>
          <ChevronDown size={14} className={styles.chevron} aria-hidden="true" />
        </>
      }
    >
      {({ close }) => (
        <>
          {user && (
            <div className={styles.identity}>
              <span className={styles.userName}>{user.username}</span>
              <span className={styles.userRole}>{t(`roles.${user.role}`)}</span>
            </div>
          )}

          {onModeChange && (
            <div className={styles.settingBlock}>
              <div className={styles.setting}>
                <span className={styles.settingLabel}>{t("header.detailLevel")}</span>
                <SegmentedControl
                  label={t("header.detailLevel")}
                  size="sm"
                  options={modeOptions}
                  value={mode}
                  onChange={onModeChange}
                />
              </div>
              <p className={styles.settingNote}>
                {t("header.detailAll")} {!screenHasModes && t("header.detailNoSimple")}
              </p>
            </div>
          )}
          <div className={styles.setting}>
            <span className={styles.settingLabel}>{t("header.language")}</span>
            <SegmentedControl
              label={t("header.language")}
              size="sm"
              options={LANGUAGE_OPTIONS}
              value={i18n.resolvedLanguage ?? i18n.language}
              onChange={setLanguage}
            />
          </div>
          <div className={styles.setting}>
            <span className={styles.settingLabel}>{t("header.theme")}</span>
            <SegmentedControl label={t("header.theme")} size="sm" options={themeOptions} value={theme} onChange={setTheme} />
          </div>
          <div className={styles.setting}>
            <span className={styles.settingLabel}>{t("header.density")}</span>
            <SegmentedControl
              label={t("header.density")}
              size="sm"
              options={densityOptions}
              value={density}
              onChange={setDensity}
            />
          </div>

          <div className={popoverStyles.divider} />
          <span className={popoverStyles.sectionLabel} id="account-menu-setup">
            {t("header.setup")}
          </span>
          <ul className={styles.links} aria-labelledby="account-menu-setup">
            {setupScreens.map((screen) => (
              <li key={screen.key}>
                <Link to={screenPath(screen.key)} className={popoverStyles.option} onClick={close}>
                  <screen.icon size={14} aria-hidden="true" />
                  {t(`screens.${screen.key}`)}
                </Link>
              </li>
            ))}
          </ul>
          {onShowShortcuts && (
            <button
              type="button"
              className={popoverStyles.option}
              onClick={() => {
                close();
                onShowShortcuts();
              }}
            >
              <Keyboard size={14} aria-hidden="true" />
              {t("header.shortcuts")}
              <kbd className={styles.kbd}>?</kbd>
            </button>
          )}

          {user && (
            <>
              <div className={popoverStyles.divider} />
              {user.kind === "user" && (
                <button
                  type="button"
                  className={popoverStyles.option}
                  onClick={() => {
                    close();
                    session.changePassword();
                  }}
                >
                  <KeyRound size={14} aria-hidden="true" />
                  {t("auth.changePassword")}
                </button>
              )}
              <button
                type="button"
                className={popoverStyles.option}
                onClick={() => {
                  close();
                  session.logout();
                }}
              >
                <LogOut size={14} aria-hidden="true" />
                {t("auth.logout")}
              </button>
            </>
          )}
        </>
      )}
    </Popover>
  );
}
