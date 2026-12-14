CREATE TABLE public.protection_lot (
    chain_id bigint NOT NULL, wallet text NOT NULL, token text NOT NULL,
    lot_id text PRIMARY KEY, origin text NOT NULL CHECK (origin IN ('BOT','MANUAL','UNRESOLVED')),
    decimals smallint NOT NULL CHECK(decimals BETWEEN 0 AND 36),
    remaining_raw numeric(78,0) NOT NULL CHECK(remaining_raw >= 0),
    basis_sda numeric CHECK(basis_sda >= 0), realized_sda numeric NOT NULL DEFAULT 0,
    partial_done boolean NOT NULL, trailing_armed boolean NOT NULL,
    peak numeric CHECK(peak > 0), trail numeric CHECK(trail > 0),
    revision bigint NOT NULL DEFAULT 0
);
CREATE TABLE public.protection_lot_decision (
    intent_id text PRIMARY KEY REFERENCES public.protection_intent,
    lot_id text NOT NULL REFERENCES public.protection_lot,
    revision bigint NOT NULL, reference_price numeric NOT NULL CHECK(reference_price > 0),
    action text NOT NULL CHECK (action IN ('PARTIAL_SELL','FULL_SELL')),
    reason text NOT NULL CHECK (reason IN ('LOSS_LIMIT','HARD_TP','FIRST_PROFIT_PARTIAL','TRAILING_STOP')),
    UNIQUE(lot_id,revision)
);
CREATE TABLE public.protection_lot_application (
    tx_id text PRIMARY KEY REFERENCES public.protection_accounting,
    intent_id text NOT NULL UNIQUE REFERENCES public.protection_lot_decision,
    allocated_basis_sda numeric NOT NULL, proceeds_sda numeric NOT NULL
);
