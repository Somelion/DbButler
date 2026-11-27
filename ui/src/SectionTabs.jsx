import { Link } from "react-router";
import { useTranslation } from "react-i18next";
import styles from "./SectionTabs.module.css";
import { screenPath, sectionScreens } from "./routes";

// The screens of one navigation section (UX3: History, Queries, Indexes) as
// a row of tabs at the top of the page. They are links, not an ARIA
// tablist: each one is its own page with its own URL, title and Back
// button behaviour, so a <nav> with aria-current is the honest semantics.
export default function SectionTabs({ section, screenKey, targetId }) {
  const { t } = useTranslation();
  const sectionLabel = t(`sections.${section}`);
  return (
    <nav className={styles.tabs} aria-label={t("sections.tabsLabel", { section: sectionLabel })}>
      <ul className={styles.list}>
        {sectionScreens(section).map((screen) => {
          const current = screen.key === screenKey;
          return (
            <li key={screen.key}>
              <Link
                to={screenPath(screen.key, targetId)}
                className={`${styles.tab} ${current ? styles.current : ""}`}
                aria-current={current ? "page" : undefined}
              >
                <screen.icon size={15} aria-hidden="true" />
                {t(`screens.${screen.key}`)}
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}
