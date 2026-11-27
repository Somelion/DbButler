import { useTranslation } from "react-i18next";
import { ChevronDown, CircleUser, KeyRound, LogOut, Monitor, Moon, Sun } from "lucide-react";
import styles from "./UserMenu.module.css";
import { Popover, SegmentedControl, popoverStyles } from "./components";
import { useCurrentUser } from "./CurrentUser";
import { LANGUAGES, setLanguage } from "./i18n";
import { useTheme } from "./theme";

const LANGUAGE_OPTIONS = LANGUAGES.map((l) => ({ value: l.code, label: l.label, ariaLabel: l.name }));

// The account menu at the right end of the top bar (UX2): who you are, the
// per-browser preferences (language, theme, density) and the account
// actions (change password, log out). Replaces the language and theme
// switches that sat in the header and the user block at the bottom of the
// navigation rail, so the header holds at most the detail-level toggle,
// the database switcher and this menu.
export default function UserMenu() {
  const { t, i18n } = useTranslation();
  const session = useCurrentUser();
  const { theme, setTheme, density, setDensity } = useTheme();
  const user = session?.user;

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
