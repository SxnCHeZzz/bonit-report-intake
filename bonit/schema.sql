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
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    event TEXT NOT NULL, object_id TEXT NOT NULL, payload TEXT NOT NULL
);
