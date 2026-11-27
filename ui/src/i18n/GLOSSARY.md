# UI translation glossary (English → Estonian)

One term, one translation — use these everywhere. Tone: plain, friendly, second
person singular ("sina": *vali*, *vajuta*, *sinu andmebaas*), short sentences,
no bureaucratic phrasing. Estonian quotation marks „…“. Times like "kell 07.00".

## Never translate
Product and feature names that are code or protocols: DbButler, PostgreSQL, SQL,
pg_stat_statements, HypoPG, pev2, MCP, Prometheus, Grafana, Slack, Teams, Discord,
Docker; SQL keywords and commands (VACUUM, ANALYZE, CREATE INDEX, CONCURRENTLY,
EXPLAIN, NOT VALID, lock_timeout …); setting, column, role and function names
(shared_buffers, n_live_tup, pg_monitor, pg_ls_waldir() …); lock mode names
(ACCESS EXCLUSIVE …); API values; URLs; keyboard keys (Esc, Enter).

## Capitalisation and labels (both languages)
- **Sentence case** for every button, menu item, label, heading, chart title and
  column header: "Run deep scan now", "Active sessions by wait state", not
  "Run Deep Scan Now". Only proper names keep their capitals: screen names
  ("Table Health", "What-if"), products, and SQL keywords ("Run VACUUM").
- **Buttons say what they do**: verb + object ("Track finding…", "Copy error
  details"). No bare nouns or jargon ("Deep-dive", "Track…"). A trailing "…"
  means the button opens a dialog that asks for more before anything happens.
- **Toggle buttons** (aria-pressed) keep the same label in both states; the
  pressed style and aria-pressed carry the state.
- Advisor check names (Advisor tabs and check titles such as "Unused Indexes")
  are a catalogue of names and keep Title Case for now (see
  docs/ux_review/UX_AUDIT_REPORT.md, F6).

## Screens and areas
| English | Eesti |
|---|---|
| Dashboard | Töölaud |
| Activity | Tegevused |
| Trends | Trendid |
| Time Machine | Ajamasin |
| Weekly Reports | Nädalaaruanded |
| Workload Map | Koormuskaart |
| Table Health | Tabelite tervis |
| Query Intelligence | Päringuanalüüs |
| Query History | Päringuajalugu |
| Plan Regressions | Plaanide taandareng |
| AI Analysis | Tehisaru analüüs |
| Advisor | Nõustaja |
| What-if Indexes | What-if indeksid |
| Migration Linter | Migratsioonide linter |
| Config Tuning | Seadistuse häälestus |
| Index Testing | Indeksite testimine |
| Archive | Arhiiv |
| Connections | Ühendused |
| Settings | Seaded |
| Diagnose now | Diagnoosi kohe |
| Monitor / Analyze / Advise / Configure (nav groups) | Jälgi / Analüüsi / Soovita / Seadista |
| History / Queries / Indexes (nav sections, UX3) | Ajalugu / Päringud / Indeksid |
| Setup (account menu: Connections, Settings, Users, Audit log) | Seadistus |
| Go to (Ctrl+K palette) | Mine |
| Keyboard shortcuts | Kiirklahvid |
| Time range: 1 hour · 6 hours · 24 hours · 7 days · 30 days (one wording on every screen, never "24h"/"7d") | Ajavahemik: 1 tund · 6 tundi · 24 tundi · 7 päeva · 30 päeva |

## Terms
| English | Eesti |
|---|---|
| database (monitored target) | andmebaas |
| connection | ühendus |
| finding / findings | leid / leiud |
| severity | raskusaste |
| Critical / Attention / Healthy / Info / Unknown | Kriitiline / Tähelepanu / Korras / Info / Teadmata |
| table / column / schema / index | tabel / veerg / skeem / indeks |
| partition / partitioned table | partitsioon / partitsioneeritud tabel |
| materialized view | materialiseeritud vaade |
| query / queries | päring / päringud |
| query plan | päringuplaan |
| lock / blocked / blocker | lukk / blokeeritud / blokeerija |
| session | seanss |
| transaction | tehing |
| idle in transaction | jõude tehingus |
| dead rows / live rows | surnud read / elusad read |
| bloat | paisumine |
| cache hit rate | vahemälu tabamus |
| wraparound (XID) | ümbermähkumine (XID) |
| replication / replica / slot | replikatsioon / replika / pesa |
| backup / WAL archiving | varundus / WAL-i arhiveerimine |
| foreign key | võõrvõti |
| join (noun) | liitmine |
| DB time | andmebaasiaeg |
| deep scan | süvaskannimine |
| statistics | statistika |
| migration | migratsioon |
| incident | intsident |
| snapshot | hetktõmmis |
| timeline | ajatelg |
| window (time) | ajavahemik |
| report | aruanne |
| webhook | veebikonks |
| token | võti (token) |
| target / monitored database | andmebaas |
| Simple / Advanced (detail level) | Lihtne / Täpsem |
| light / dark / system (theme) | hele / tume / süsteemi järgi |

## Actions (buttons)
| English | Eesti |
|---|---|
| Save / Saving… | Salvesta / Salvestamine… |
| Cancel | Tühista |
| Close | Sulge |
| Apply | Rakenda |
| Copy / Copied | Kopeeri / Kopeeritud |
| Retry / Try again | Proovi uuesti |
| Refresh | Värskenda |
| Archive / Restore | Arhiveeri / Taasta |
| Delete / Remove | Kustuta / Eemalda |
| Test connection | Testi ühendust |
| Run / Running… | Käivita / Käib… |
| Loading… | Laadimine… |
| Show more / Show less | Näita rohkem / Näita vähem |
| Find | Otsi |
| Full screen / Exit full screen | Täisekraan / Välju täisekraanist |
| Analyze all / Vacuum all | Analüüsi kõik / Vacuumi kõik |
