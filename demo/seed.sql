-- Demo dataset for pgdba-demo-target — intentionally contains a handful of
-- realistic anti-patterns so a first run of `docker compose --profile demo up`
-- has something for every view to show, rather than empty states.
-- This is NOT a schema-design template — see PostgreDba's own Advisor
-- findings once you connect to this target for what it flags here and why.

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
-- Hypothetical indexes for the What-if Indexes screen (installed by
-- demo/Dockerfile; needs no preload).
CREATE EXTENSION IF NOT EXISTS hypopg;

CREATE TABLE customers (
    id         BIGSERIAL PRIMARY KEY,
    email      TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Deliberately unindexed FK — Index Advisor should flag this.
CREATE TABLE orders (
    id          BIGSERIAL PRIMARY KEY,
    customer_id BIGINT NOT NULL REFERENCES customers(id),
    -- Deliberately float for money — Schema Lint should flag this.
    total       DOUBLE PRECISION NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE order_items (
    id           BIGSERIAL PRIMARY KEY,
    order_id     BIGINT NOT NULL REFERENCES orders(id),
    product_name TEXT NOT NULL,
    quantity     INTEGER NOT NULL,
    -- Deliberately float for money — a second Schema Lint hit.
    unit_price   REAL NOT NULL
);
CREATE INDEX idx_order_items_order_id ON order_items(order_id);

-- Duplicate indexes — Index Advisor should flag these as redundant.
CREATE INDEX idx_customers_email ON customers(email);
CREATE INDEX idx_customers_email_dup ON customers(email);

-- Never queried against below — Index Advisor should flag this as unused.
CREATE INDEX idx_customers_created_at ON customers(created_at);

-- ~5,000 customers, ~20,000 orders, ~40,000 order_items.
INSERT INTO customers (email, created_at)
SELECT
    'customer' || g || '@example.com',
    now() - (random() * interval '365 days')
FROM generate_series(1, 5000) AS g;

INSERT INTO orders (customer_id, total, created_at)
SELECT
    (random() * 4999 + 1)::bigint,
    round((random() * 500 + 5)::numeric, 2),
    now() - (random() * interval '180 days')
FROM generate_series(1, 20000) AS g;

INSERT INTO order_items (order_id, product_name, quantity, unit_price)
SELECT
    (random() * 19999 + 1)::bigint,
    'Product ' || (random() * 50)::int,
    (random() * 4 + 1)::int,
    round((random() * 80 + 5)::numeric, 2)
FROM generate_series(1, 40000) AS g;

ANALYZE customers;
ANALYZE orders;
ANALYZE order_items;

-- Simulate unvacuumed bloat on orders: bulk-rewrite ~40% of rows (still
-- creates a new MVCC row version even though the value is unchanged), then
-- raise this table's autovacuum threshold so the dead tuples stick around
-- long enough to actually see in Table Health / Dashboard. NOT a real-world
-- recommendation — purely so this demo has bloat worth looking at.
UPDATE orders SET total = total * 1.0 WHERE id % 5 IN (0, 1);
ALTER TABLE orders SET (autovacuum_vacuum_scale_factor = 0.9, autovacuum_analyze_scale_factor = 0.9);

-- A handful of representative query patterns so pg_stat_statements — and
-- Query Intelligence / Diagnose Now / Schema Lint's query checks — have
-- real entries to show instead of an empty state.

-- Missing-index lookup, run a few times so it accrues a meaningful call count.
SELECT * FROM orders WHERE customer_id = 42;
SELECT * FROM orders WHERE customer_id = 108;
SELECT * FROM orders WHERE customer_id = 501;

-- SELECT * anti-pattern.
SELECT * FROM order_items WHERE order_id = 1000;

-- Deep OFFSET pagination anti-pattern.
SELECT id, total, created_at FROM orders ORDER BY created_at DESC LIMIT 20 OFFSET 5000;

-- NOT IN with a subquery anti-pattern.
SELECT * FROM customers WHERE id NOT IN (SELECT customer_id FROM orders);

-- Workload Map. Three relationships, one of each kind the map tells apart:
--   customers <- orders       FK, joined below — and the FK is unindexed
--   orders    <- order_items  FK, joined below, indexed
--   orders    <- refunds      joined below on refunds.order_ref, but no FK
--                             declared (the dashed "joined without FK" edge)
--   customers <- customer_notes  FK declared, never joined (dotted edge)
-- The joins write intervals as '60 days'::interval, not interval '60 days':
-- pg_stat_statements normalizes the latter to "interval $1", which no longer
-- parses, so the Workload Map couldn't plan it.
CREATE TABLE refunds (
    id         BIGSERIAL PRIMARY KEY,
    order_ref  BIGINT NOT NULL,          -- deliberately no REFERENCES orders(id)
    amount     NUMERIC(10, 2) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO refunds (order_ref, amount, created_at)
SELECT (random() * 19999 + 1)::bigint, round((random() * 50 + 1)::numeric, 2), now() - (random() * interval '90 days')
FROM generate_series(1, 1500);

CREATE TABLE customer_notes (
    id          BIGSERIAL PRIMARY KEY,
    customer_id BIGINT NOT NULL REFERENCES customers(id),
    note        TEXT NOT NULL
);
CREATE INDEX idx_customer_notes_customer_id ON customer_notes(customer_id);
INSERT INTO customer_notes (customer_id, note)
SELECT (random() * 4999 + 1)::bigint, 'Called about order ' || g FROM generate_series(1, 300) AS g;
ANALYZE refunds;
ANALYZE customer_notes;

SELECT c.email, count(o.id) AS orders, sum(o.total) AS spent
FROM customers c JOIN orders o ON o.customer_id = c.id
WHERE c.created_at > now() - '60 days'::interval
GROUP BY c.email ORDER BY spent DESC LIMIT 20;

SELECT o.id, o.created_at, sum(oi.quantity * oi.unit_price) AS order_value
FROM orders o JOIN order_items oi ON oi.order_id = o.id
WHERE o.created_at > now() - '7 days'::interval
GROUP BY o.id, o.created_at;

SELECT o.customer_id, sum(r.amount) AS refunded
FROM refunds r JOIN orders o ON o.id = r.order_ref
WHERE r.created_at > now() - '30 days'::interval
GROUP BY o.customer_id ORDER BY refunded DESC LIMIT 10;

-- Refactoring Advisor: an append-mostly log that every query filters by time
-- and a retention job trims — the textbook range-partitioning candidate.
-- ~30 MB; the rule's size floor defaults to 1 GB, so set
-- REFACTOR_PARTITION_MIN_TABLE_MB=5 in .env to see it fire here.
CREATE TABLE audit_log (
    id         BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    detail     TEXT
);
INSERT INTO audit_log (created_at, actor, action, detail)
SELECT now() - (random() * interval '180 days'),
       'user-' || (random() * 200)::int,
       (ARRAY['login', 'view', 'update', 'export', 'delete'])[1 + floor(random() * 5)::int],
       md5(random()::text) || md5(random()::text)
FROM generate_series(1, 250000);
CREATE INDEX idx_audit_log_created_at ON audit_log(created_at);
ANALYZE audit_log;

SELECT action, count(*) FROM audit_log WHERE created_at > now() - '1 day'::interval GROUP BY action;
SELECT id, actor, action FROM audit_log
WHERE created_at > now() - '7 days'::interval AND action = 'export'
ORDER BY created_at DESC LIMIT 50;
DELETE FROM audit_log WHERE created_at < now() - '175 days'::interval;

-- Physical bloat with no dead rows (Sprint 9): a job-lock table in the
-- style of ShedLock — a handful of rows updated constantly. Here the
-- history is compressed into one burst: 40,000 rows (~22 MB) come and go,
-- with the five real lock rows written last, at the end of the file.
-- VACUUM turns the deleted rows into free space but can't shrink the file,
-- because the live rows sit in its last pages. The result: 0 dead rows,
-- ~99% of the file empty. Table Health's Bloat column and the Dashboard's
-- Bloat tile show it, with pg_repack / VACUUM FULL as the fix — not VACUUM.
CREATE TABLE job_locks (
    name       TEXT PRIMARY KEY,
    lock_until TIMESTAMPTZ NOT NULL,
    locked_at  TIMESTAMPTZ NOT NULL,
    locked_by  TEXT NOT NULL
);
INSERT INTO job_locks (name, lock_until, locked_at, locked_by)
SELECT 'history-' || g, now(), now(), repeat('x', 500)
FROM generate_series(1, 40000) AS g;
INSERT INTO job_locks (name, lock_until, locked_at, locked_by) VALUES
    ('invoiceExport', now() + interval '5 minutes', now(), 'app-1'),
    ('reminderMailer', now() + interval '1 minute', now(), 'app-2'),
    ('nightlyCleanup', now() - interval '1 hour', now() - interval '2 hours', 'app-1'),
    ('currencyRates', now() + interval '10 minutes', now(), 'app-3'),
    ('reportWarmup', now() - interval '5 minutes', now() - interval '6 minutes', 'app-2');
DELETE FROM job_locks WHERE name LIKE 'history-%';
VACUUM job_locks;
ANALYZE job_locks;

-- A queue table (Sprint 12): jobs are inserted, picked up and deleted, so
-- 300,000 went through it and 2,000 are waiting now. Without a vacuum since,
-- it's 99% dead rows and ~45 MB of mostly empty file. DbButler classifies it
-- as a queue (Table Health shows the chip): no dead-rows finding, since dead
-- rows are a queue's normal state, but a physical-bloat finding and an
-- autovacuum suggestion that triggers on a row count. The high threshold
-- below only keeps autovacuum away so the demo state lasts — NOT a
-- real-world recommendation; it also shows up as this table's override.
CREATE TABLE job_queue (
    id         BIGSERIAL PRIMARY KEY,
    queue      TEXT NOT NULL DEFAULT 'default',
    payload    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
) WITH (autovacuum_vacuum_threshold = 10000000, autovacuum_analyze_threshold = 10000000);
INSERT INTO job_queue (payload)
SELECT repeat(md5(g::text), 3) FROM generate_series(1, 300000) AS g;
DELETE FROM job_queue WHERE id <= 298000;
ANALYZE job_queue;

-- A forgotten two-phase transaction: prepared, then never committed or rolled
-- back — what a crashed transaction manager leaves behind. It holds back the
-- vacuum horizon for this database from here on, so the Dashboard's Vacuum
-- Horizon tile has a real holder to show: VACUUM can't remove rows deleted
-- after this point until it's resolved. (The orders bloat above was created
-- before it, so VACUUM still cleans that up.) To clear it:
--   ROLLBACK PREPARED 'demo_forgotten_2pc';
-- Needs max_prepared_transactions > 0 (set in docker-compose.yml); skipped
-- otherwise, so the rest of the seed still works without it.
CREATE TABLE payment_batches (
    id         BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

SELECT current_setting('max_prepared_transactions')::int > 0 AS can_prepare \gset
\if :can_prepare
BEGIN;
INSERT INTO payment_batches DEFAULT VALUES;
PREPARE TRANSACTION 'demo_forgotten_2pc';
\endif
