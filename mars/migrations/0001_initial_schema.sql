-- Migration 0001: Initial schema for jobs table
-- This migration creates the jobs table with all required columns and constraints.
-- Uses CREATE TABLE IF NOT EXISTS to be safe for existing databases.

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    client TEXT NOT NULL,
    request_key TEXT NOT NULL,
    video_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    error TEXT,
    initial_status TEXT NOT NULL,
    response_code INTEGER NOT NULL,
    claim_token TEXT,
    lease_until REAL,
    analysis_deadline REAL,
    created_at REAL NOT NULL,
    UNIQUE(client, request_key)
);

-- Create the schema_migrations table to track applied migrations
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL
);