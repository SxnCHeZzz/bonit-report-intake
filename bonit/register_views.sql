DROP VIEW IF EXISTS email_registry;
CREATE VIEW email_registry AS
SELECT e.id AS email_id, e.sender, e.subject, NULLIF(e.received,'') AS received,
       e.registered, e.region, e.period, e.region_confirmed,
       CASE
         WHEN NOT e.parsed OR EXISTS (SELECT 1 FROM files f WHERE f.email_id=e.id
              AND (f.state IN ('hold','conflict','missing','unavailable') OR f.archive_state='issues')) THEN 'error'
         WHEN EXISTS (SELECT 1 FROM files f WHERE f.email_id=e.id
              AND (f.state<>'stored' OR f.archive_state='pending'))
              OR EXISTS (SELECT 1 FROM layout_queue q WHERE q.email_id=e.id) THEN 'storage_pending'
         WHEN EXISTS (SELECT 1 FROM links l WHERE l.email_id=e.id AND l.status<>'ignored'
              AND NOT EXISTS (SELECT 1 FROM web_link_confirmations c WHERE c.link_id=l.id)) THEN 'cloud'
         WHEN NOT e.region_confirmed OR e.region='' OR e.period='' THEN 'region'
         WHEN EXISTS (SELECT 1 FROM files f WHERE f.email_id=e.id
              AND f.review='pending' AND f.kind<>'Служебный файл' AND f.archive_state='' AND f.source<>'original' AND f.file_format<>'.eml') THEN 'review'
         WHEN COALESCE(w.completed,0)=1 THEN 'done'
         ELSE 'review'
       END AS status
FROM emails e LEFT JOIN web_letters w ON w.email_id=e.id;

DROP VIEW IF EXISTS file_registry;
CREATE VIEW file_registry AS
WITH RECURSIVE linked(file_id, link_id) AS (
    SELECT id, link_id FROM files WHERE link_id IS NOT NULL
    UNION ALL
    -- Look up children by parent to keep each recursive step bounded.
    SELECT child.id, linked.link_id FROM linked
    JOIN files child INDEXED BY file_parent ON child.parent_id=linked.file_id
    WHERE child.link_id IS NULL
)
SELECT f.id AS file_id, f.email_id, e.region, e.period, f.name AS original_name,
       f.storage_path, f.kind, f.form_code, f.direction, f.file_format, f.source,
       f.review AS acceptance_status, f.state AS storage_status, f.archive_state,
       COALESCE(NULLIF(f.archive_issue,''),f.issue) AS issue,
       f.relative_name, linked.link_id
FROM files f JOIN emails e ON e.id=f.email_id LEFT JOIN linked ON linked.file_id=f.id;

CREATE TRIGGER IF NOT EXISTS web_letter_insert_revision AFTER INSERT ON web_letters
BEGIN UPDATE emails SET revision=revision+1 WHERE id=NEW.email_id; END;
CREATE TRIGGER IF NOT EXISTS web_letter_update_revision AFTER UPDATE ON web_letters
WHEN OLD.completed IS NOT NEW.completed OR OLD.informational IS NOT NEW.informational
BEGIN UPDATE emails SET revision=revision+1 WHERE id=NEW.email_id; END;
CREATE TRIGGER IF NOT EXISTS web_link_confirm_revision AFTER INSERT ON web_link_confirmations
BEGIN UPDATE emails SET revision=revision+1 WHERE id=(SELECT email_id FROM links WHERE id=NEW.link_id); END;
CREATE TRIGGER IF NOT EXISTS web_link_reopen_revision AFTER DELETE ON web_link_confirmations
BEGIN UPDATE emails SET revision=revision+1 WHERE id=(SELECT email_id FROM links WHERE id=OLD.link_id); END;

-- Previously informational letters could be completed with unreviewed attachments.
UPDATE web_letters SET completed=0 WHERE informational=1 AND completed=1
 AND EXISTS (SELECT 1 FROM files f WHERE f.email_id=web_letters.email_id
     AND f.review='pending' AND f.kind<>'Служебный файл' AND f.archive_state=''
     AND f.source<>'original' AND f.file_format<>'.eml');
