-- SonorAD — Migración PostgreSQL 001 (Fase 3.5E)
-- Persistencia durable de trabajos, referencias autoritativas de checkpoints,
-- credenciales D03, propiedad de paquetes y cuotas idempotentes.
-- NOTA: job_leases y job_fencing_counters permanecen en SqliteLeaseCoordinator hasta Fase 3.5F.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'local',
    mode TEXT NOT NULL DEFAULT 'both',
    original_filename TEXT NOT NULL DEFAULT '',
    proxy_sha256 TEXT NOT NULL DEFAULT '',
    processing_params JSONB NOT NULL DEFAULT '{}'::jsonb,
    params_fingerprint TEXT NOT NULL DEFAULT '',
    planned_blocks JSONB NOT NULL DEFAULT '[]'::jsonb,
    identification JSONB,
    state TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    progress_percent INTEGER NOT NULL DEFAULT 0,
    progress_message TEXT NOT NULL DEFAULT '',
    total_blocks INTEGER NOT NULL DEFAULT 0,
    completed_blocks INTEGER NOT NULL DEFAULT 0,
    error_report JSONB,
    proxy_key TEXT,
    manifest_key TEXT,
    identification_key TEXT,
    expires_at TIMESTAMPTZ,
    version INTEGER NOT NULL DEFAULT 1,
    schema_version INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs (state);
CREATE INDEX IF NOT EXISTS idx_jobs_dedup ON jobs (owner_id, proxy_sha256, mode);
CREATE INDEX IF NOT EXISTS idx_jobs_work_id ON jobs (work_id);

CREATE TABLE IF NOT EXISTS checkpoint_references (
    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    block_index INTEGER NOT NULL,
    block_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    object_key TEXT NOT NULL,
    fencing_token BIGINT NOT NULL,
    generation BIGINT NOT NULL,
    params_fingerprint TEXT NOT NULL DEFAULT '',
    proxy_sha256 TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    size_bytes BIGINT NOT NULL DEFAULT 0,
    committed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (job_id, block_index),
    CONSTRAINT uq_checkpoint_job_block_gen UNIQUE (job_id, block_id, generation)
);

CREATE INDEX IF NOT EXISTS idx_checkpoint_refs_job ON checkpoint_references (job_id);

CREATE TABLE IF NOT EXISTS client_credentials (
    client_id TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL,
    hash_scheme TEXT NOT NULL DEFAULT 'hmac-sha256-v1',
    secret_version INTEGER NOT NULL DEFAULT 1,
    ip_hash TEXT NOT NULL DEFAULT '',
    revoked BOOLEAN NOT NULL DEFAULT FALSE,
    revoked_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_client_credentials_revoked ON client_credentials (revoked);

CREATE TABLE IF NOT EXISTS package_owners (
    work_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'local',
    job_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_package_owners_owner ON package_owners (owner_id);

CREATE TABLE IF NOT EXISTS quota_records (
    day TEXT NOT NULL,
    scope TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    prompt_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens BIGINT NOT NULL DEFAULT 0,
    reserved_tokens BIGINT NOT NULL DEFAULT 0,
    max_tokens BIGINT NOT NULL DEFAULT 800000,
    max_requests INTEGER NOT NULL DEFAULT 200,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (day, scope)
);

CREATE TABLE IF NOT EXISTS quota_reservations (
    reservation_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    day TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT '',
    job_id TEXT NOT NULL DEFAULT '',
    estimated_tokens BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'RESERVED',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    released_at TIMESTAMPTZ,
    FOREIGN KEY (day, scope) REFERENCES quota_records(day, scope) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_quota_reservations_day_scope ON quota_reservations (day, scope);
