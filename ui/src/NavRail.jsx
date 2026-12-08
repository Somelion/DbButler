import { Link } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "./api";
import { PanelLeftClose, PanelLeftOpen } from "lucide-react";
import styles from "./NavRail.module.css";
import { StatusDot } from "./components";
import { roleAtLeast, useCurrentUser } from "./CurrentUser";
import { NAV_GROUPS, navEntries, screenAvailable, screenPath, useCurrentScreen } from "./routes";
import { useTheme } from "./theme";

// Per-database screens link to the selected database and are disabled
// until it is connected. Sticky beside the scrolling page.
//
// UX3: 13 entries instead of 22. Related screens share one entry (a
// section: History, Queries, Indexes) and show each other as tabs at the
// top of the page; Connections, Settings, Users and Audit log are in the
// account menu (UserMenu). The rail can be collapsed to icons at any
// width (remembered per browser, like the theme); below 900px it always is.
export default function NavRail({ connected, activeTarget, badges = {} }) {
  const { t } = useTranslation();
  const session = useCurrentUser();
  const user = session?.user;
  const { screenKey } = useCurrentScreen();
  const { navCollapsed, setNavCollapsed } = useTheme();

  return (
    <nav className={styles.rail} aria-label={t("nav.main")}>
      <div className={styles.brand}>
        <span className={styles.logoTile} aria-hidden="true">
          <svg
            width="18"
            height="18"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2.2"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <ellipse cx="12" cy="5" rx="8" ry="3" />
            <path d="M4 5v6c0 1.66 3.58 3 8 3s8-1.34 8-3V5" />
            <path d="M4 11v6c0 1.66 3.58 3 8 3s8-1.34 8-3v-6" />
          </svg>
        </span>
        <span className={styles.brandText}>
          <span className={styles.brandName}>DbButler</span>
          <span className={styles.instance}>
            <StatusDot
              tone={connected ? "healthy" : "unknown"}
              label={connected ? t("nav.connected") : t("nav.notConnected")}
              hideLabel
            />
            <span className={styles.instanceName} title={activeTarget ? `${activeTarget.host}:${activeTarget.port}` : undefined}>
              {activeTarget ? activeTarget.name : t("nav.noDatabase")}
            </span>
          </span>
        </span>
      </div>

      {NAV_GROUPS.map((group) => (
        <div key={group.key} className={styles.group}>
          <h2 className={styles.groupLabel} id={`nav-group-${group.key}`}>
            {t(`navGroups.${group.key}`)}
          </h2>
          <ul className={styles.list} aria-labelledby={`nav-group-${group.key}`}>
            {navEntries(group.key)
              .map((entry) => ({
                ...entry,
                screens: entry.screens.filter((s) => !s.role || roleAtLeast(user?.role, s.role)),
              }))
              .filter((entry) => entry.screens.length > 0)
              .map((entry) => {
                // While the database can't be reached, a section opens on
                // its first screen that works from collected history.
                const first = entry.screens.find((s) => screenAvailable(s, activeTarget)) ?? entry.screens[0];
                const label = entry.section ? t(`sections.${entry.section}`) : t(`screens.${first.key}`);
                const disabled = first.scope === "target" && !activeTarget;
                // Reachable, but shows "needs a live connection" for now.
                const offline = !disabled && !screenAvailable(first, activeTarget);
                const badge = badges[entry.key] > 0 ? badges[entry.key] : null;
                // A section is current on any of its screens, not only the
                // one its link points to.
                const current = entry.screens.some((s) => s.key === screenKey);
                const content = (
                  <>
                    <entry.icon size={16} className={styles.icon} aria-hidden="true" />
                    <span className={styles.label}>{label}</span>
                    {offline && <span className="sr-only">, {t("nav.needsConnection")}</span>}
                    {badge && (
                      <span className={styles.badge}>
                        {badge}
                        <span className="sr-only"> {t("nav.new")}</span>
                      </span>
                    )}
                  </>
                );
                return (
                  <li key={entry.key}>
                    {disabled ? (
                      <span className={`${styles.item} ${styles.disabled}`} aria-disabled="true" title={t("nav.connectFirst")}>
                        {content}
                      </span>
                    ) : (
                      <Link
                        to={screenPath(first.key, activeTarget?.id)}
                        className={`${styles.item} ${current ? styles.active : ""} ${offline ? styles.offline : ""}`}
                        aria-current={current ? "page" : undefined}
                        title={[
                          entry.section ? `${label}: ${entry.screens.map((s) => t(`screens.${s.key}`)).join(", ")}` : label,
                          offline && t("nav.needsConnection"),
                        ]
                          .filter(Boolean)
                          .join(" — ")}
                      >
                        {content}
                      </Link>
                    )}
                  </li>
                );
              })}
          </ul>
        </div>
      ))}

      <div className={styles.footer}>
        <button
          type="button"
          className={styles.collapse}
          onClick={() => setNavCollapsed(!navCollapsed)}
          aria-pressed={navCollapsed}
          title={navCollapsed ? t("nav.expand") : t("nav.collapse")}
        >
          {navCollapsed ? <PanelLeftOpen size={16} aria-hidden="true" /> : <PanelLeftClose size={16} aria-hidden="true" />}
          <span className={styles.label}>{t("nav.collapse")}</span>
        </button>
        <AppVersion />
      </div>
    </nav>
  );
}

// The deployed release, so it's easy to tell what's running.
function AppVersion() {
  const { t } = useTranslation();
  const { data } = useQuery({
    queryKey: ["app-version"],
    queryFn: ({ signal }) => api.getVersion({ signal }),
    staleTime: Infinity,
    retry: false,
  });
  if (!data?.version) return null;
  return (
    <span className={styles.version} title={t("nav.version", { version: data.version })}>
      v{data.version}
    </span>
  );
}
