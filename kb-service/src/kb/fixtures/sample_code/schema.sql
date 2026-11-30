CREATE TABLE users (
    id BIGINT PRIMARY KEY,
    username VARCHAR(64) NOT NULL UNIQUE,
    password_hash VARCHAR(256) NOT NULL,
    refresh_token VARCHAR(512)
);

CREATE TABLE invoices (
    id BIGINT PRIMARY KEY,
    account_id BIGINT NOT NULL,
    amount_cents BIGINT NOT NULL,
    idempotency_key VARCHAR(64) NOT NULL UNIQUE
);

SELECT account_id, SUM(amount_cents) FROM invoices GROUP BY account_id;
