-- 003: the checkout recovery worker stores a final response by order (`WHERE order_id = ...`).
-- Without an index that is a sequential scan of every idempotency key on each recovered order.
CREATE INDEX idempotency_keys_order_idx ON idempotency_keys (order_id) WHERE order_id IS NOT NULL;
