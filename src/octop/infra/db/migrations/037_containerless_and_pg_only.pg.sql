-- 037: Containerless PG workspace files and PostgreSQL-only server schema.
-- SQLite schema remains frozen at version 36 for desktop local caches and legacy unit tests.

CREATE TABLE IF NOT EXISTS agent_workspace_files (
    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
    path TEXT COLLATE "C" NOT NULL,
    content_text TEXT,
    blob_sha256 TEXT,
    media_type TEXT,
    byte_size BIGINT NOT NULL DEFAULT 0 CHECK (byte_size >= 0),
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    PRIMARY KEY (agent_id, path),
    CHECK (
        (content_text IS NOT NULL AND blob_sha256 IS NULL)
        OR (content_text IS NULL AND blob_sha256 IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_agent_workspace_files_agent ON agent_workspace_files(agent_id);

CREATE OR REPLACE FUNCTION octop_source_workspace_file_dirty() RETURNS trigger LANGUAGE plpgsql AS $$ DECLARE target_agent TEXT; BEGIN target_agent := COALESCE(NEW.agent_id, OLD.agent_id); UPDATE resource_source_heads SET dirty_revision = dirty_revision + 1 WHERE user_id IN (SELECT user_id FROM agents WHERE agent_id = target_agent AND user_id IS NOT NULL); RETURN NULL; END; $$;

DROP TRIGGER IF EXISTS source_workspace_file_dirty ON agent_workspace_files;

CREATE TRIGGER source_workspace_file_dirty AFTER INSERT OR UPDATE OR DELETE ON agent_workspace_files FOR EACH ROW EXECUTE FUNCTION octop_source_workspace_file_dirty();

DELETE FROM execution_sandboxes WHERE NOT EXISTS (SELECT 1 FROM execution_nodes WHERE role <> 'web' AND state <> 'stopped');

DELETE FROM execution_workspaces WHERE NOT EXISTS (SELECT 1 FROM execution_nodes WHERE role <> 'web' AND state <> 'stopped');

UPDATE execution_sandbox_budget SET limit_bytes = 0, sandbox_bytes = 0, pressure_until = 0 WHERE id = 1 AND NOT EXISTS (SELECT 1 FROM execution_nodes WHERE role <> 'web' AND state <> 'stopped');

-- Desktop schedule admission (also applied to an already initialized 1.1 preview).
ALTER TABLE cron_jobs ADD COLUMN IF NOT EXISTS desktop_project_id TEXT REFERENCES company_projects(project_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS desktop_installation_hash TEXT,
    ADD COLUMN IF NOT EXISTS desktop_binding_id TEXT,
    ADD COLUMN IF NOT EXISTS desktop_approved_at DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS desktop_last_task_id TEXT;

CREATE TABLE IF NOT EXISTS desktop_cron_runs (
    task_id TEXT PRIMARY KEY,
    cron_id TEXT NOT NULL REFERENCES cron_jobs(cron_id) ON DELETE CASCADE,
    fire_key TEXT NOT NULL,
    binding_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    expires_at BIGINT NOT NULL,
    UNIQUE (cron_id, fire_key)
);

CREATE INDEX IF NOT EXISTS cron_desktop_installation ON cron_jobs(user_id, desktop_installation_hash) WHERE desktop_binding_id IS NOT NULL;

CREATE OR REPLACE FUNCTION octop_cron_reapprove() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.desktop_binding_id := NULL; NEW.desktop_approved_at := NULL; NEW.desktop_project_id := NULL; NEW.desktop_installation_hash := NULL; NEW.desktop_last_task_id := NULL; NEW.last_status := CASE WHEN NEW.task_type='agent' THEN 'needs_device' ELSE NULL END; NEW.last_error := NULL; RETURN NEW; END; $$;

CREATE OR REPLACE TRIGGER cron_desktop_reapprove BEFORE UPDATE OF prompt,schedule_spec,model,session_key,fresh_thread,mcp_servers,task_type ON cron_jobs
    FOR EACH ROW WHEN ((OLD.prompt,OLD.schedule_spec,OLD.model,OLD.session_key,OLD.fresh_thread,OLD.mcp_servers,OLD.task_type)
      IS DISTINCT FROM (NEW.prompt,NEW.schedule_spec,NEW.model,NEW.session_key,NEW.fresh_thread,NEW.mcp_servers,NEW.task_type))
    EXECUTE FUNCTION octop_cron_reapprove();

CREATE OR REPLACE FUNCTION octop_cron_receipt() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN UPDATE cron_jobs SET last_status=CASE NEW.status WHEN 'completed' THEN 'ok' WHEN 'failed' THEN 'error' ELSE NEW.status END WHERE cron_id=(SELECT cron_id FROM desktop_cron_runs WHERE task_id=NEW.task_id) AND desktop_last_task_id=NEW.task_id; RETURN NEW; END; $$;

CREATE OR REPLACE TRIGGER cron_desktop_receipt AFTER INSERT OR UPDATE OF status ON company_runtime_tasks
    FOR EACH ROW WHEN (left(NEW.task_id,5)='sjob_') EXECUTE FUNCTION octop_cron_receipt();

UPDATE _schema_version SET version = 37;
