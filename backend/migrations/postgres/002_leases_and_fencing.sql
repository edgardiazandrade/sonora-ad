-- SonorAD — Migración PostgreSQL 002 (Fase 3.5F)
-- Coordinación distribuida de leases y contadores monotónicos de fencing en PostgreSQL.
-- Reglas:
-- 1. Todas las marcas temporales usan TIMESTAMPTZ y reloj del servidor PostgreSQL (NOW()).
-- 2. job_fencing_counters nunca se elimina ni reinicia al liberar o expirar un lease.
-- 3. job_leases garantiza como máximo un propietario vigente por job_id (PRIMARY KEY).

CREATE TABLE IF NOT EXISTS job_fencing_counters (
    job_id TEXT PRIMARY KEY,
    fencing_token BIGINT NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS job_leases (
    job_id TEXT PRIMARY KEY REFERENCES job_fencing_counters(job_id) ON DELETE RESTRICT,
    worker_id TEXT NOT NULL,
    lease_id TEXT NOT NULL UNIQUE,
    fencing_token BIGINT NOT NULL CHECK (fencing_token >= 1),
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT uq_job_leases_job_token UNIQUE (job_id, fencing_token)
);

CREATE INDEX IF NOT EXISTS idx_job_leases_expires_at ON job_leases (expires_at);
CREATE INDEX IF NOT EXISTS idx_job_leases_worker_id ON job_leases (worker_id);
