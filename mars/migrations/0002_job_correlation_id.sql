-- Migration 0002: correlation ID HTTP-запроса, создавшего Job
ALTER TABLE jobs ADD COLUMN correlation_id TEXT;
