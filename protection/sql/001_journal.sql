-- Apply once to a fresh database in one transaction. Never delete/reseed the
-- singleton on release: its generation must survive revocation and restarts.
CREATE TABLE public.protection_lease (
    singleton boolean PRIMARY KEY CHECK (singleton),
    generation bigint NOT NULL CHECK (generation >= 0),
    holder text,
    expires_at timestamptz NOT NULL
);
INSERT INTO public.protection_lease VALUES (true, 0, NULL, '-infinity');

CREATE TABLE public.protection_intent (
    intent_id text PRIMARY KEY,
    chain_id bigint NOT NULL CHECK (chain_id > 0),
    wallet text NOT NULL CHECK (wallet ~ '^0x[0-9a-f]{40}$'),
    token text NOT NULL CHECK (token ~ '^0x[0-9a-f]{40}$'),
    router text NOT NULL CHECK (router ~ '^0x[0-9a-f]{40}$'),
    amount_raw numeric(78,0) NOT NULL CHECK (amount_raw > 0),
    role text NOT NULL CHECK (role IN ('scanner_buy','protection_sell')),
    approval boolean NOT NULL,
    unwrap boolean NOT NULL,
    CHECK (role <> 'scanner_buy' OR (NOT approval AND NOT unwrap)),
    created_generation bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    UNIQUE (intent_id, chain_id, wallet)
);
CREATE UNIQUE INDEX protection_one_open_trade ON public.protection_intent(chain_id, wallet, token)
    WHERE completed_at IS NULL;

CREATE TABLE public.protection_tx (
    tx_id text PRIMARY KEY CHECK (tx_id ~ '^mock:[0-9a-f]{64}$'),
    intent_id text NOT NULL,
    chain_id bigint NOT NULL,
    wallet text NOT NULL,
    step text NOT NULL CHECK (step IN ('approval', 'swap', 'unwrap', 'buy_swap')),
    router text NOT NULL,
    target text NOT NULL,
    recipient text NOT NULL,
    wrapped text NOT NULL,
    idempotency_key text NOT NULL UNIQUE,
    nonce bigint NOT NULL CHECK (nonce >= 0),
    amount_raw numeric(78,0) NOT NULL CHECK (amount_raw > 0),
    prepared_generation bigint NOT NULL,
    prepared_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    broadcast_at timestamptz,
    broadcast_generation bigint,
    consumed_nonce_seen bigint CHECK (consumed_nonce_seen > nonce),
    CHECK ((broadcast_at IS NULL) = (broadcast_generation IS NULL)),
    UNIQUE (intent_id, step),
    UNIQUE (chain_id, wallet, nonce),
    FOREIGN KEY (intent_id, chain_id, wallet)
        REFERENCES public.protection_intent(intent_id, chain_id, wallet)
);
CREATE TABLE public.protection_receipt (
    tx_id text PRIMARY KEY REFERENCES public.protection_tx,
    block_hash text NOT NULL CHECK (block_hash ~ '^0x[0-9a-f]{64}$'),
    success boolean NOT NULL,
    spent_raw numeric(78,0) NOT NULL CHECK (spent_raw >= 0),
    received_raw numeric(78,0) NOT NULL CHECK (received_raw >= 0),
    observed_generation bigint NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
-- The marker IS the booked movement, not an instruction to append a second
-- out-of-transaction ledger entry. Unwrap confirmation never rebooks a swap.
CREATE TABLE public.protection_accounting (
    tx_id text PRIMARY KEY REFERENCES public.protection_receipt,
    intent_id text NOT NULL UNIQUE REFERENCES public.protection_intent,
    spent_raw numeric(78,0) NOT NULL CHECK (spent_raw > 0),
    received_raw numeric(78,0) NOT NULL CHECK (received_raw > 0),
    booked_generation bigint NOT NULL,
    booked_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
