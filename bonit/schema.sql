PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS emails (
    id TEXT PRIMARY KEY, origin TEXT NOT NULL UNIQUE, raw_hash TEXT NOT NULL,
    subject TEXT NOT NULL, sender TEXT NOT NULL, sent TEXT NOT NULL, received TEXT NOT NULL,
    registered TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, message_id TEXT NOT NULL,
    body TEXT NOT NULL, region TEXT NOT NULL DEFAULT '', period TEXT NOT NULL DEFAULT '',
    region_evidence TEXT NOT NULL DEFAULT '', parsed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS email_hash ON emails(raw_hash);
CREATE TABLE IF NOT EXISTS letter_folders (
    email_id TEXT PRIMARY KEY REFERENCES emails(id), name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY, email_id TEXT NOT NULL REFERENCES emails(id),
    url TEXT NOT NULL, domain TEXT NOT NULL, name TEXT NOT NULL, size INTEGER,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','added','ignored')),
    UNIQUE(email_id, url)
);
CREATE TABLE IF NOT EXISTS web_link_waivers (
    link_id INTEGER PRIMARY KEY REFERENCES links(id), reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY, email_id TEXT NOT NULL REFERENCES emails(id),
    parent_id TEXT REFERENCES files(id), link_id INTEGER REFERENCES links(id),
    origin TEXT NOT NULL, source TEXT NOT NULL, name TEXT NOT NULL, relative_name TEXT NOT NULL,
    stage_path TEXT NOT NULL, storage_path TEXT NOT NULL UNIQUE, file_format TEXT NOT NULL,
    sha256 TEXT NOT NULL, size INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
    issue TEXT NOT NULL DEFAULT '', archive_state TEXT NOT NULL DEFAULT '',
    archive_issue TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, direction TEXT NOT NULL,
    farm TEXT NOT NULL, qualifier TEXT NOT NULL, evidence TEXT NOT NULL,
    review TEXT NOT NULL DEFAULT 'pending', report_key TEXT,
    UNIQUE(email_id, origin)
);
CREATE INDEX IF NOT EXISTS file_hash ON files(sha256, size);
CREATE INDEX IF NOT EXISTS file_parent ON files(parent_id);
CREATE TABLE IF NOT EXISTS retired_storage_paths (
    path TEXT PRIMARY KEY, file_id TEXT NOT NULL REFERENCES files(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS accepted_key ON files(report_key) WHERE review = 'accepted';
CREATE TABLE IF NOT EXISTS file_workbook_forms (
    file_id TEXT PRIMARY KEY NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    sheets TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS online_form_receipts (
    region TEXT NOT NULL, period TEXT NOT NULL, form_code TEXT NOT NULL,
    PRIMARY KEY (region, period, form_code)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    event TEXT NOT NULL, object_id TEXT NOT NULL, payload TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS audit_object ON audit(object_id, id);

CREATE TABLE IF NOT EXISTS email_sources (
    origin TEXT PRIMARY KEY NOT NULL,
    email_id TEXT NOT NULL REFERENCES emails(id),
    received TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS email_sources_letter ON email_sources(email_id);
CREATE TABLE IF NOT EXISTS import_queue (
    origin TEXT PRIMARY KEY NOT NULL, sha256 TEXT NOT NULL, stage_path TEXT NOT NULL UNIQUE,
    region TEXT NOT NULL, received TEXT NOT NULL, period TEXT NOT NULL,
    retry_at INTEGER NOT NULL DEFAULT 0, issue TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS archive_retries (
    file_id TEXT PRIMARY KEY REFERENCES files(id), retry_at INTEGER NOT NULL,
    failures INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS files_link ON files(link_id);
CREATE INDEX IF NOT EXISTS emails_region_period ON emails(region,period);
CREATE TABLE IF NOT EXISTS region_folders (
    region TEXT PRIMARY KEY NOT NULL,
    path TEXT NOT NULL UNIQUE,
    path_key TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS layout_queue (
    email_id TEXT PRIMARY KEY NOT NULL REFERENCES emails(id),
    issue TEXT NOT NULL DEFAULT '',
    attempted TEXT NOT NULL DEFAULT ''
);

CREATE TRIGGER IF NOT EXISTS email_required_id BEFORE INSERT ON emails WHEN NEW.id IS NULL OR NEW.id=''
BEGIN SELECT RAISE(ABORT,'Email ID required'); END;
CREATE TRIGGER IF NOT EXISTS email_id_immutable BEFORE UPDATE OF id ON emails WHEN NEW.id IS NOT OLD.id
BEGIN SELECT RAISE(ABORT,'Email ID is immutable'); END;
CREATE TRIGGER IF NOT EXISTS file_insert_relations BEFORE INSERT ON files
WHEN NEW.id IS NULL OR NEW.id=''
 OR (NEW.link_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM links WHERE id=NEW.link_id AND email_id=NEW.email_id))
 OR (NEW.parent_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM files WHERE id=NEW.parent_id AND email_id=NEW.email_id))
BEGIN SELECT RAISE(ABORT,'Invalid file identity or relation'); END;
CREATE TRIGGER IF NOT EXISTS file_update_relations BEFORE UPDATE OF id,email_id,parent_id,link_id ON files
WHEN NEW.id IS NOT OLD.id OR NEW.email_id IS NOT OLD.email_id OR NEW.parent_id IS NOT OLD.parent_id
 OR (NEW.link_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM links WHERE id=NEW.link_id AND email_id=NEW.email_id))
BEGIN SELECT RAISE(ABORT,'Invalid file identity or relation'); END;
CREATE TRIGGER IF NOT EXISTS link_owner_immutable BEFORE UPDATE OF email_id ON links WHEN NEW.email_id IS NOT OLD.email_id
BEGIN SELECT RAISE(ABORT,'Link owner is immutable'); END;

CREATE TRIGGER IF NOT EXISTS file_insert_status BEFORE INSERT ON files
WHEN NEW.state NOT IN ('pending','stored','hold','conflict','missing','unavailable')
 OR NEW.review NOT IN ('pending','accepted','duplicate','previous')
 OR NEW.archive_state NOT IN ('','pending','done','issues')
BEGIN SELECT RAISE(ABORT,'Invalid file status'); END;
CREATE TRIGGER IF NOT EXISTS file_update_status BEFORE UPDATE OF state,review,archive_state ON files
WHEN (NEW.state IS NOT OLD.state AND NEW.state NOT IN ('pending','stored','hold','conflict','missing','unavailable'))
 OR (NEW.review IS NOT OLD.review AND NEW.review NOT IN ('pending','accepted','duplicate','previous'))
 OR (NEW.archive_state IS NOT OLD.archive_state AND NEW.archive_state NOT IN ('','pending','done','issues'))
BEGIN SELECT RAISE(ABORT,'Invalid file status'); END;

CREATE TRIGGER IF NOT EXISTS file_changes_revision AFTER UPDATE ON files
WHEN OLD.state IS NOT NEW.state OR OLD.review IS NOT NEW.review OR OLD.archive_state IS NOT NEW.archive_state
 OR OLD.kind IS NOT NEW.kind OR OLD.direction IS NOT NEW.direction OR OLD.qualifier IS NOT NEW.qualifier
 OR OLD.link_id IS NOT NEW.link_id OR OLD.storage_path IS NOT NEW.storage_path OR OLD.issue IS NOT NEW.issue
BEGIN UPDATE emails SET revision=revision+1 WHERE id=NEW.email_id; END;
CREATE TRIGGER IF NOT EXISTS file_insert_revision AFTER INSERT ON files
BEGIN UPDATE emails SET revision=revision+1 WHERE id=NEW.email_id; END;
CREATE TRIGGER IF NOT EXISTS link_changes_revision AFTER UPDATE ON links WHEN OLD.status IS NOT NEW.status
BEGIN UPDATE emails SET revision=revision+1 WHERE id=NEW.email_id; END;

-- Attempts are append-only after completion. The partial index also serializes retries.
CREATE TABLE IF NOT EXISTS database_scans (
    id INTEGER PRIMARY KEY, file_id TEXT NOT NULL REFERENCES files(id), sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','ok','partial','error')),
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished TEXT, version INTEGER NOT NULL DEFAULT 1,
    result TEXT NOT NULL DEFAULT '{}', issue TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS scan_active ON database_scans(file_id) WHERE status IN ('queued','running');
CREATE INDEX IF NOT EXISTS scan_latest ON database_scans(file_id,id DESC);
CREATE INDEX IF NOT EXISTS scan_queue ON database_scans(status,id);
CREATE TRIGGER IF NOT EXISTS queue_stored_database AFTER UPDATE OF state ON files
WHEN NEW.state='stored' AND NEW.file_format='.fdb' AND OLD.state!='stored'
BEGIN
    INSERT INTO database_scans(file_id,sha256,status)
    SELECT NEW.id,NEW.sha256,'queued' WHERE NOT EXISTS
    (SELECT 1 FROM database_scans WHERE file_id=NEW.id AND sha256=NEW.sha256);
END;
CREATE TRIGGER IF NOT EXISTS queue_new_database AFTER INSERT ON files
WHEN NEW.state='stored' AND NEW.file_format='.fdb'
BEGIN
    INSERT INTO database_scans(file_id,sha256,status) VALUES(NEW.id,NEW.sha256,'queued');
END;
CREATE TABLE IF NOT EXISTS database_comparisons (
    id INTEGER PRIMARY KEY, first_id TEXT NOT NULL REFERENCES files(id),
    second_id TEXT NOT NULL REFERENCES files(id), snapshot TEXT NOT NULL,
    decision TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(first_id < second_id)
);
CREATE INDEX IF NOT EXISTS comparison_latest ON database_comparisons(first_id,second_id,id DESC);
CREATE TABLE IF NOT EXISTS database_series_files (
    file_id TEXT PRIMARY KEY REFERENCES files(id), series TEXT NOT NULL, snapshot TEXT NOT NULL,
    current INTEGER NOT NULL CHECK(current IN (0,1))
);
CREATE UNIQUE INDEX IF NOT EXISTS series_current ON database_series_files(series) WHERE current=1;
