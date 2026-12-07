CREATE TABLE provider_credentials (
    provider TEXT PRIMARY KEY NOT NULL CHECK (provider IN ('gemini', 'openrouter')),
    source TEXT NOT NULL CHECK (source IN ('managed', 'environment', 'disabled')),
    credential_revision INTEGER NOT NULL CHECK (credential_revision >= 1),
    key_version TEXT,
    envelope_json TEXT,
    updated_at_utc TEXT NOT NULL,
    CHECK (
        (source = 'managed'
         AND key_version IS NOT NULL AND length(key_version) > 0
         AND envelope_json IS NOT NULL AND length(envelope_json) > 0)
        OR (source IN ('environment', 'disabled')
            AND key_version IS NULL
            AND envelope_json IS NULL)
    )
);
