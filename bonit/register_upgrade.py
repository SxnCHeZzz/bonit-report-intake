"""Additive migrations shared by existing registries and new installations."""

import re


VERSION = 4
FORM_CODE = re.compile(r'(?:КРС|Лаб)-[1-9][0-9]?(?:\.[1-9][0-9]?)?', re.I)


def form_code(kind, qualifier):
    if kind in {'КРС-8', 'КРС-9'}:
        return kind
    if kind == 'Приложение' and FORM_CODE.fullmatch(qualifier):
        prefix, number = qualifier.split('-', 1)
        return ('КРС' if prefix.casefold() == 'крс' else 'Лаб') + '-' + number
    return ''


def upgrade(db, version):
    if version >= VERSION:
        return
    db.execute('BEGIN IMMEDIATE')
    with db:
        db.execute("ALTER TABLE files ADD COLUMN form_code TEXT NOT NULL DEFAULT ''")
        db.execute("ALTER TABLE files ADD COLUMN publish_attempt TEXT NOT NULL DEFAULT ''")
        db.execute('ALTER TABLE emails ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
        db.executemany('UPDATE files SET form_code=? WHERE id=?', (
            (form_code(row['kind'], row['qualifier']), row['id'])
            for row in db.execute('SELECT id,kind,qualifier FROM files').fetchall()))
        db.execute('INSERT INTO email_sources(origin,email_id,received) SELECT origin,id,received FROM emails')
        db.execute(f'PRAGMA user_version={VERSION}')
