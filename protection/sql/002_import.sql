-- Apply explicitly to an isolated staging database, as its staging owner.
-- No dependencies on, grants to, or writes into the execution journal.
CREATE SCHEMA IF NOT EXISTS protection_import;

CREATE TABLE IF NOT EXISTS protection_import.datasets (
    dataset text PRIMARY KEY CHECK (length(trim(dataset)) > 0),
    fingerprint text NOT NULL UNIQUE,
    staged_at timestamptz NOT NULL DEFAULT current_timestamp
);
CREATE TABLE IF NOT EXISTS protection_import.documents (
    dataset text NOT NULL REFERENCES protection_import.datasets,
    source text NOT NULL CHECK (source IN ('trade','accounting','bridge')),
    original bytea NOT NULL,
    sha256 text GENERATED ALWAYS AS (encode(sha256(original), 'hex')) STORED,
    body jsonb NOT NULL CHECK (jsonb_typeof(body) = 'object'
        AND body = ltrim(convert_from(original, 'UTF8'), chr(65279))::jsonb),
    PRIMARY KEY (dataset, source)
);

CREATE OR REPLACE VIEW protection_import.positions AS
SELECT dataset, p.key AS token, v->>'position_id' AS position_id,
       v->>'buy_tx' AS buy_tx, v->>'source' AS reported_owner,
       (v->>'initial_quantity')::numeric AS initial_quantity_raw,
       (v->>'remaining_quantity')::numeric AS remaining_quantity_raw,
       (v->>'token_amount_raw')::numeric AS token_amount_raw,
       (v->>'initial_cost_basis')::numeric AS initial_cost_basis_sda,
       (v->>'remaining_cost_basis')::numeric AS remaining_cost_basis_sda,
       (v->>'sold_cost_basis')::numeric AS sold_cost_basis_sda,
       (v->>'realized_proceeds')::numeric AS realized_proceeds_sda,
       (v->>'realized_pnl')::numeric AS realized_pnl_sda,
       (v->>'profit_partial_done')::boolean AS profit_partial_done,
       (v->>'trailing_armed')::boolean AS trailing_armed,
       nullif(v->>'highest_price_since_trailing_activation','')::numeric AS trailing_peak,
       nullif(v->>'current_trailing_price','')::numeric AS trailing_price, v AS record
FROM protection_import.documents
CROSS JOIN LATERAL jsonb_each(body->'positions') p(key,v)
WHERE source = 'trade';

-- These are distinct observations, not additive ledgers. Do not invent lots
-- or ownership when a legacy aggregate has no explicit buy_lots.
CREATE OR REPLACE VIEW protection_import.lots AS
SELECT dataset, 'trade.buy_lots'::text AS collection, token, n AS ordinal,
       v->>'tx' AS buy_tx, v->>'source' AS reported_owner,
       (v->>'quantity_raw')::numeric AS quantity_raw,
       (v->>'remaining_quantity_raw')::numeric AS remaining_quantity_raw,
       NULL::numeric AS quantity_tokens, (v->>'decimals')::integer AS decimals,
       (v->>'cost_basis_sda')::numeric AS cost_basis_sda,
       (v->>'remaining_cost_basis_sda')::numeric AS remaining_cost_basis_sda,
       NULL::numeric AS open_pnl_sda, v AS record
FROM protection_import.positions
CROSS JOIN LATERAL jsonb_array_elements(record->'buy_lots') WITH ORDINALITY a(v,n)
UNION ALL
SELECT dataset, 'accounting.open_positions', v->>'token', n, v->>'buy_tx',
       v->>'source', NULL, NULL, (v->>'quantity')::numeric, (v->>'decimals')::integer,
       (v->>'cost_basis_sda')::numeric, NULL, (v->>'open_pnl_sda')::numeric, v
FROM protection_import.documents
CROSS JOIN LATERAL jsonb_array_elements(body->'open_positions') WITH ORDINALITY a(v,n)
WHERE source = 'accounting';

CREATE OR REPLACE VIEW protection_import.pnl AS
SELECT dataset, source, body->>'daily_pnl_date' AS daily_pnl_date,
       (body->>'daily_realized_pnl_sda')::numeric AS daily_realized_pnl_sda,
       (body->>'realized_pnl_sda')::numeric AS realized_pnl_sda,
       (body->>'open_pnl_sda')::numeric AS open_pnl_sda,
       (body->>'total_pnl_sda')::numeric AS total_pnl_sda
FROM protection_import.documents WHERE source IN ('trade','accounting');

CREATE OR REPLACE VIEW protection_import.history AS
SELECT dataset, source, collection, n AS ordinal, coalesce(v->>'token',v->>'contract') AS token,
       coalesce(v->>'tx',v->>'swap_tx') AS tx, v->>'action' AS action,
       v->>'source' AS reported_owner, v->>'at' AS reported_at,
       (v->>'cost_basis_sda')::numeric AS cost_basis_sda,
       (v->>'proceeds_sda')::numeric AS proceeds_sda,
       (v->>'realized_pnl_sda')::numeric AS realized_pnl_sda,
       (v->>'net_pnl_sda')::numeric AS net_pnl_sda,
       (v->>'pnl_sda')::numeric AS pnl_sda, (v->>'gross_pnl_sda')::numeric AS gross_pnl_sda,
       v AS record
FROM protection_import.documents
JOIN (VALUES ('trade','trades'), ('trade','manual_disposals'), ('trade','manual_imports'),
             ('trade','dust_reconciliations'), ('trade','accounting_repairs'),
             ('accounting','buy_transactions'), ('accounting','sell_transactions'),
             ('accounting','bot_unresolved_transactions'), ('accounting','external_transfer_outs'),
             ('accounting','unmatched_transfer_outs'), ('bridge','last_actions'),
             ('accounting','unmatched_sells')) AS c(source,collection) USING (source)
CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN collection='unmatched_sells'
    THEN body#>'{excluded_external_activity,unmatched_sells}' ELSE body->collection END)
    WITH ORDINALITY a(v,n);

-- Includes the terminal sell_intent archive and legacy bridge lists. These
-- rows are an inventory, NOT outstanding work. Retain the source key or ordinal.
CREATE OR REPLACE VIEW protection_import.pending AS
WITH inventory AS (
    SELECT dataset, source, collection, key AS source_key, NULL::bigint AS ordinal, v
    FROM protection_import.documents
    CROSS JOIN (VALUES ('pending_buys'),('pending_sells'),('sell_intents'),('sell_retry')) c(collection)
    CROSS JOIN LATERAL jsonb_each(body->collection) e(key,v)
    WHERE source='trade'
    UNION ALL
    SELECT dataset, source, collection, NULL, n, v
    FROM protection_import.documents
    JOIN (VALUES ('trade','legacy_pending_sells'),('bridge','pending_buy'),
        ('bridge','pending_sell'),('bridge','legacy_pending_sell')) c(source,collection) USING(source)
    CROSS JOIN LATERAL jsonb_array_elements(body->collection) WITH ORDINALITY a(v,n)
)
SELECT dataset, source, collection, source_key, ordinal,
       coalesce(v->>'token', CASE WHEN jsonb_typeof(v)='string' THEN v#>>'{}'
                     WHEN collection IN ('pending_buys','pending_sells') THEN source_key END) AS token,
       v->>'sell_intent_id' AS reported_intent_id, v->>'stage' AS stage,
       v->>'status' AS status, v->>'nonce' AS reported_nonce,
       v->>'swap_tx' AS swap_tx, v->>'unwrap_tx' AS unwrap_tx, v AS record FROM inventory;
