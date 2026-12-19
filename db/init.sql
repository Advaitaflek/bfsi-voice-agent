CREATE TABLE IF NOT EXISTS customers (
    customer_id SERIAL PRIMARY KEY,
    full_name VARCHAR(100) NOT NULL,
    phone VARCHAR(15) UNIQUE NOT NULL,
    pan_last4 VARCHAR(4) NOT NULL,
    kyc_status VARCHAR(24) NOT NULL CHECK (kyc_status IN ('VERIFIED', 'PENDING_VIDEO_KYC', 'REJECTED')),
    credit_score INT NOT NULL,
    existing_sip_inr INT NOT NULL DEFAULT 0,
    preapproved_loan_inr INT NOT NULL DEFAULT 0,
    pin_hash TEXT,
    failed_auth_attempts INT NOT NULL DEFAULT 0,
    locked_until TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS callbacks (
    callback_id SERIAL PRIMARY KEY,
    session_id VARCHAR(64),
    customer_id INT REFERENCES customers(customer_id) ON DELETE SET NULL,
    topic VARCHAR(120) NOT NULL,
    preferred_slot VARCHAR(60) NOT NULL,
    redacted_notes TEXT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'SCHEDULED' CHECK (status IN ('SCHEDULED', 'CANCELLED')),
    cancelled_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS call_sessions (
    session_id VARCHAR(64) PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at TIMESTAMPTZ,
    duration_sec INT,
    total_turns INT NOT NULL DEFAULT 0,
    barge_in_count INT NOT NULL DEFAULT 0,
    tool_calls_count INT NOT NULL DEFAULT 0,
    compliance_violations INT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS call_audit_logs (
    log_id SERIAL PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL,
    speaker VARCHAR(16) NOT NULL CHECK (speaker IN ('USER', 'AGENT', 'SYSTEM')),
    raw_redacted_text TEXT NOT NULL,
    pii_detected_types TEXT[] NOT NULL DEFAULT '{}',
    compliance_status VARCHAR(32) NOT NULL CHECK (
        compliance_status IN ('COMPLIANT', 'PII_MASKED', 'VIOLATION_GUARANTEED_RETURN', 'AUTH_BLOCKED')
    ),
    ttfa_ms INT,
    server_ttfa_ms INT,
    client_ttfa_ms INT,
    tool_latency_ms INT,
    barge_in_flush_ms INT,
    turn_id INT,
    is_barge_in BOOLEAN NOT NULL DEFAULT FALSE,
    tool_called VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_session_id ON call_audit_logs(session_id, log_id);
CREATE INDEX IF NOT EXISTS idx_audit_turn_id ON call_audit_logs(session_id, turn_id, log_id);
CREATE INDEX IF NOT EXISTS idx_callbacks_session_id ON callbacks(session_id, callback_id);

INSERT INTO customers (full_name, phone, pan_last4, kyc_status, credit_score, existing_sip_inr, preapproved_loan_inr)
VALUES
    ('Rohan Kulkarni', '9820112233', '4821', 'VERIFIED', 785, 15000, 650000),
    ('Priya Nair', '9819445566', '9034', 'PENDING_VIDEO_KYC', 742, 5000, 0),
    ('Amitabh Deshmukh', '9765001122', '1198', 'VERIFIED', 810, 25000, 1200000)
ON CONFLICT (phone) DO NOTHING;
