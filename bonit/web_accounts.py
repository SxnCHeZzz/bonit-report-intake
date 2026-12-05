"""Operator accounts and browser sessions for the local web application."""

import getpass
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path


EMAIL = re.compile(r'[^\s@]+@[^\s@]+\.[^\s@]+')
LOGIN = re.compile(r'[A-Za-z0-9._-]{1,48}')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS local_admin (
    id INTEGER PRIMARY KEY CHECK(id=1), email TEXT NOT NULL, salt BLOB NOT NULL, hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY, login TEXT NOT NULL, account_version TEXT NOT NULL, expires INTEGER NOT NULL
);
'''


@dataclass(frozen=True)
class Operator:
    name: str
    regions: frozenset[str] = frozenset()
    admin: bool = False

    def sees(self, region):
        return self.admin or region in self.regions


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()


def new_hash(password):
    if not 12 <= len(password) <= 256:
        raise ValueError('Укажите пароль длиной от 12 до 256 символов')
    salt = secrets.token_bytes(16)
    return salt, password_hash(password, salt)


def make_password_hash():
    salt, value = new_hash(getpass.getpass('Пароль оператора: '))
    return f'{salt.hex()}:{value}'


def load_accounts(path):
    accounts = {}
    for name, config in json.loads(path.read_text(encoding='utf-8')).items():
        name = name.strip().casefold()
        if len(name) > 254 or not (LOGIN.fullmatch(name) or EMAIL.fullmatch(name)):
            raise ValueError('Укажите адрес электронной почты или логин оператора')
        if name in accounts:
            raise ValueError('Имя входа оператора повторяется')
        salt, expected = config['password_hash'].split(':')
        if not re.fullmatch(r'[a-f0-9]{32}', salt) or not re.fullmatch(r'[a-f0-9]{128}', expected):
            raise ValueError('Сформируйте хеш пароля командой --hash-password')
        regions = frozenset(config.get('regions', []))
        if not all(isinstance(code, str) and re.fullmatch(r'[0-9]{2,3}', code) for code in regions):
            raise ValueError('Коды регионов в конфигурации должны быть строками из 2–3 цифр')
        accounts[name] = (Operator(name, regions, config.get('admin') is True), bytes.fromhex(salt), expected)
    if not any(operator.admin for operator, _, _ in accounts.values()):
        raise ValueError('Назначьте хотя бы одного администратора')
    return accounts


def account_version(record):
    _, salt, expected = record
    return hashlib.sha256(salt + expected.encode()).hexdigest()


def session_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class SessionStore:
    def __init__(self, data, accounts):
        self.path = Path(data) / 'web-access.sqlite3'
        self.accounts = accounts
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    def needs_setup(self):
        if self.accounts is not None:
            return False
        with self.connect() as db:
            return db.execute('SELECT 1 FROM local_admin').fetchone() is None

    def create_admin(self, email, password):
        if self.accounts is not None:
            raise PermissionError('Учётные записи уже настроены')
        email = email.strip().casefold()
        if len(email) > 254 or not EMAIL.fullmatch(email):
            raise ValueError('Введите адрес электронной почты')
        salt, value = new_hash(password)
        with self.connect() as db:
            result = db.execute('INSERT OR IGNORE INTO local_admin VALUES (1,?,?,?)', (email, salt, value))
            if result.rowcount != 1:
                raise PermissionError('Администратор уже создан. Войдите в свою учётную запись.')
        return Operator(email, admin=True)

    def account(self, db, name):
        if self.accounts is not None:
            return self.accounts.get(name)
        row = db.execute('SELECT salt,hash FROM local_admin WHERE email=?', (name,)).fetchone()
        return (Operator(name, admin=True), *row) if row else None

    def sign_in(self, name, password):
        if len(password) > 256 or len(name) > 254:
            return None
        with self.connect() as db:
            record = self.account(db, name.strip().casefold())
        operator, salt, expected = record or (None, bytes(16), '0' * 128)
        return operator if hmac.compare_digest(password_hash(password, salt), expected) else None

    def issue(self, operator, remember):
        lifetime = 30 * 24 * 60 * 60 if remember else 12 * 60 * 60
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.connect() as db:
            version = account_version(self.account(db, operator.name))
            db.execute('DELETE FROM sessions WHERE expires<=?', (now,))
            db.execute('INSERT INTO sessions VALUES (?,?,?,?)',
                       (session_digest(token), operator.name, version, now + lifetime))
        return token, lifetime if remember else None

    def operator(self, token):
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
            return None
        with self.connect() as db:
            session = db.execute('SELECT login,account_version FROM sessions WHERE token=? AND expires>?',
                                 (session_digest(token), int(time.time()))).fetchone()
            if session:
                record = self.account(db, session[0])
                if record and hmac.compare_digest(session[1], account_version(record)):
                    return record[0]
        return None

    def revoke(self, token):
        if token:
            with self.connect() as db:
                db.execute('DELETE FROM sessions WHERE token=?', (session_digest(token),))
