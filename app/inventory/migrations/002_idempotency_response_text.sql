-- 002: store idempotent responses verbatim.
--
-- jsonb normalises documents (it reorders object keys and drops insignificant whitespace), so a replay built
-- from a jsonb column is equal as JSON but not byte-identical to the response the first caller received.
-- The requirement is that a replay returns the original result, so the exact bytes are stored as text.
ALTER TABLE idempotency_keys
    ALTER COLUMN response_body TYPE text USING response_body::text;
