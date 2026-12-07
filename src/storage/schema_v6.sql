CREATE TABLE chat_attempts (
    attempt_id TEXT PRIMARY KEY NOT NULL CHECK (length(attempt_id) > 0),
    request_id TEXT NOT NULL CHECK (length(request_id) > 0),
    attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
    episode_id TEXT NOT NULL CHECK (length(episode_id) > 0),
    client_idempotency_key TEXT NOT NULL CHECK (length(client_idempotency_key) > 0),
    request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
    question TEXT NOT NULL CHECK (length(question) > 0),
    settings_revision INTEGER NOT NULL CHECK (settings_revision >= 0),
    registry_revision INTEGER NOT NULL CHECK (registry_revision >= 0),
    credential_revision TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'complete', 'failed', 'cancelled', 'timeout', 'interrupted')),
    generation INTEGER NOT NULL CHECK (generation >= 1),
    terminal_reason TEXT,
    created_at_utc TEXT NOT NULL,
    terminal_at_utc TEXT,
    answer_json TEXT,
    answer_digest TEXT,
    finish_reason TEXT,
    actual_provider TEXT,
    actual_model TEXT,
    usage_json TEXT,
    actual_cost_usd TEXT,
    UNIQUE (episode_id, client_idempotency_key),
    UNIQUE (request_id, attempt_number),
    CHECK (
        (state = 'running' AND terminal_at_utc IS NULL AND terminal_reason IS NULL)
        OR (state <> 'running' AND terminal_at_utc IS NOT NULL
            AND terminal_reason IS NOT NULL AND length(terminal_reason) > 0)
    ),
    CHECK (
        (state = 'complete'
         AND answer_json IS NOT NULL AND length(answer_json) > 0
         AND answer_digest IS NOT NULL AND length(answer_digest) = 64
         AND finish_reason IS NOT NULL AND length(finish_reason) > 0
         AND actual_provider IS NOT NULL AND length(actual_provider) > 0
         AND actual_model IS NOT NULL AND length(actual_model) > 0
         AND usage_json IS NOT NULL AND length(usage_json) > 0
         AND actual_cost_usd IS NOT NULL AND length(actual_cost_usd) > 0)
        OR (state <> 'complete' AND answer_json IS NULL AND answer_digest IS NULL)
    )
);

CREATE UNIQUE INDEX chat_attempts_one_running_per_request
    ON chat_attempts (request_id) WHERE state = 'running';

CREATE TABLE chat_events (
    attempt_id TEXT NOT NULL REFERENCES chat_attempts (attempt_id),
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('application_event', 'provider_summary')),
    stage TEXT NOT NULL CHECK (stage IN (
        'request_saved', 'evidence_loaded', 'provider_started', 'provider_summary',
        'provider_finished', 'validation_started', 'terminal')),
    status TEXT NOT NULL CHECK (status IN (
        'ok', 'failed', 'complete', 'cancelled', 'timeout', 'interrupted')),
    reason TEXT NOT NULL DEFAULT '',
    observed_at_utc TEXT NOT NULL,
    text TEXT,
    PRIMARY KEY (attempt_id, sequence),
    CHECK (
        (kind = 'provider_summary' AND stage = 'provider_summary'
         AND text IS NOT NULL AND length(text) > 0)
        OR (kind = 'application_event' AND stage <> 'provider_summary' AND text IS NULL)
    )
);
