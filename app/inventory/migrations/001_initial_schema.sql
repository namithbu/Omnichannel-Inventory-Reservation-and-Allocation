-- 001: initial schema for the inventory reservation and allocation engine.
-- Mirrors docs/DESIGN.md §5. Constraint names are referenced by the application and tests: do not rename
-- them without updating both.

-- ---------------------------------------------------------------------------------------------------------
-- Reference data: fulfilment nodes, delivery zones and SKUs (seeded by the harness, never by the API).
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE nodes (
    node_id text PRIMARY KEY,
    kind    text NOT NULL CONSTRAINT nodes_kind_valid CHECK (kind IN ('WAREHOUSE', 'STORE')),
    name    text NOT NULL
);

-- Distance from every node to every delivery zone (assumption A1).
CREATE TABLE node_distances (
    zone_id text    NOT NULL,
    node_id text    NOT NULL REFERENCES nodes (node_id),
    km      integer NOT NULL CONSTRAINT node_distances_km_nonnegative CHECK (km >= 0),
    PRIMARY KEY (zone_id, node_id)
);

CREATE TABLE skus (
    sku         text   PRIMARY KEY,
    price_minor bigint NOT NULL CONSTRAINT skus_price_positive CHECK (price_minor > 0)
);

-- ---------------------------------------------------------------------------------------------------------
-- Stock: one row per (SKU, node). The invariants the harness checks are enforced here, on every write.
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE stock (
    sku          text    NOT NULL REFERENCES skus (sku),
    node_id      text    NOT NULL REFERENCES nodes (node_id),
    initial      integer NOT NULL CONSTRAINT stock_initial_nonnegative CHECK (initial >= 0),
    available    integer NOT NULL,
    reserved     integer NOT NULL DEFAULT 0,
    sold         integer NOT NULL DEFAULT 0,
    safety_stock integer NOT NULL DEFAULT 0 CONSTRAINT stock_safety_nonnegative CHECK (safety_stock >= 0),
    PRIMARY KEY (sku, node_id),
    -- I1: conservation. sold + reserved + available = initial, always.
    CONSTRAINT stock_conservation CHECK (available + reserved + sold = initial),
    -- I3: no negative holds or sales.
    CONSTRAINT stock_nonnegative CHECK (reserved >= 0 AND sold >= 0),
    -- I2: online orders can never consume safety stock.
    CONSTRAINT stock_safety_floor CHECK (available >= LEAST(safety_stock, initial))
);

-- ---------------------------------------------------------------------------------------------------------
-- Reservations: a cart's hold, at (SKU, node) level (decision D2).
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE reservations (
    reservation_id uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    zone_id        text        NOT NULL,
    status         text        NOT NULL CONSTRAINT reservations_status_valid
                               CHECK (status IN ('HELD', 'CHECKING_OUT', 'CONSUMED', 'RELEASED', 'EXPIRED')),
    expires_at     timestamptz NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

-- The expiry sweeper only ever scans HELD reservations by expiry time.
CREATE INDEX reservations_held_expiry_idx ON reservations (expires_at) WHERE status = 'HELD';

CREATE TABLE reservation_lines (
    reservation_id uuid    NOT NULL REFERENCES reservations (reservation_id),
    sku            text    NOT NULL,
    node_id        text    NOT NULL,
    qty            integer NOT NULL CONSTRAINT reservation_lines_qty_positive CHECK (qty > 0),
    PRIMARY KEY (reservation_id, sku, node_id),
    FOREIGN KEY (sku, node_id) REFERENCES stock (sku, node_id)
);

-- ---------------------------------------------------------------------------------------------------------
-- Orders: the checkout saga's persisted state (§6.2), including the lease used for recovery (§7.6).
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE orders (
    order_id       uuid        PRIMARY KEY,
    -- I6: at most one order per reservation, ever.
    reservation_id uuid        NOT NULL UNIQUE REFERENCES reservations (reservation_id),
    status         text        NOT NULL CONSTRAINT orders_status_valid
                               CHECK (status IN ('PAYMENT_PENDING', 'PAYMENT_UNKNOWN', 'PAID', 'CONFIRMED',
                                                 'PAYMENT_DECLINED', 'VOIDING', 'PAYMENT_FAILED')),
    amount_minor   bigint      NOT NULL CONSTRAINT orders_amount_positive CHECK (amount_minor > 0),
    card_token     text        NOT NULL,
    -- I7: one charge identity per order; the provider deduplicates on it (assumption A16).
    payment_ref    text        NOT NULL UNIQUE,
    unknown_since  timestamptz,
    lease_owner    text,
    lease_until    timestamptz NOT NULL DEFAULT now(),
    attempts       integer     NOT NULL DEFAULT 0,
    failure_reason text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

-- The saga worker only scans non-terminal orders by lease expiry.
CREATE INDEX orders_active_lease_idx ON orders (lease_until)
    WHERE status IN ('PAYMENT_PENDING', 'PAYMENT_UNKNOWN', 'PAID', 'VOIDING');

-- Append-only audit trail; written in the same transaction as each order transition.
CREATE TABLE order_events (
    event_id    bigserial   PRIMARY KEY,
    order_id    uuid        NOT NULL REFERENCES orders (order_id),
    from_status text,
    to_status   text        NOT NULL,
    actor       text        NOT NULL,
    detail      jsonb,
    at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX order_events_order_idx ON order_events (order_id, event_id);

-- ---------------------------------------------------------------------------------------------------------
-- Shipments: one per node used by a confirmed order.
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE shipments (
    shipment_id uuid    PRIMARY KEY DEFAULT gen_random_uuid(),
    order_id    uuid    NOT NULL REFERENCES orders (order_id),
    node_id     text    NOT NULL REFERENCES nodes (node_id),
    km          integer NOT NULL CONSTRAINT shipments_km_nonnegative CHECK (km >= 0),
    CONSTRAINT shipments_one_per_node UNIQUE (order_id, node_id)
);

CREATE TABLE shipment_lines (
    shipment_id uuid    NOT NULL REFERENCES shipments (shipment_id),
    sku         text    NOT NULL REFERENCES skus (sku),
    qty         integer NOT NULL CONSTRAINT shipment_lines_qty_positive CHECK (qty > 0),
    PRIMARY KEY (shipment_id, sku)
);

-- ---------------------------------------------------------------------------------------------------------
-- Idempotency keys (§7.3): claim first, store the response atomically with the effect.
-- ---------------------------------------------------------------------------------------------------------
CREATE TABLE idempotency_keys (
    endpoint      text        NOT NULL,
    idem_key      text        NOT NULL,
    request_hash  text        NOT NULL,
    status        text        NOT NULL CONSTRAINT idempotency_status_valid
                              CHECK (status IN ('IN_PROGRESS', 'DONE')),
    response_code integer,
    response_body jsonb,
    order_id      uuid        REFERENCES orders (order_id),
    owner_token   uuid        NOT NULL,
    locked_until  timestamptz NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (endpoint, idem_key),
    -- A finished key always carries the response that replays must return.
    CONSTRAINT idempotency_done_has_response
        CHECK (status <> 'DONE' OR (response_code IS NOT NULL AND response_body IS NOT NULL))
);
CREATE INDEX idempotency_keys_created_idx ON idempotency_keys (created_at);
