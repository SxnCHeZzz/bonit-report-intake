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
CREATE TABLE IF NOT EXISTS users (
    login TEXT PRIMARY KEY, salt BLOB NOT NULL, hash TEXT NOT NULL, admin INTEGER NOT NULL,
    all_regions INTEGER NOT NULL, regions TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS user_profiles (
    login TEXT PRIMARY KEY REFERENCES users(login), full_name TEXT NOT NULL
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
    all_regions: bool = False
    full_name: str = ''

    @property
    def needs_profile(self):
        return not self.admin and not self.full_name

    def sees(self, region):
        return region == '' or self.can_assign_region(region)

    def can_assign_region(self, region):
        return self.admin or self.all_regions or region in self.regions


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()


def new_hash(password):
    if not 6 <= len(password) <= 256:
        raise ValueError('Укажите пароль длиной от 6 до 256 символов')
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
        accounts[name] = (Operator(name, regions, config.get('admin') is True, config.get('all_regions') is True), bytes.fromhex(salt), expected)
    if not any(operator.admin for operator, _, _ in accounts.values()):
        raise ValueError('Назначьте хотя бы одного администратора')
    return accounts


def account_version(record):
    _, salt, expected = record
    return hashlib.sha256(salt + expected.encode()).hexdigest()


def session_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def has_managed_users(data):
    path = data / 'web-access.sqlite3'
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='users' AND type='table'").fetchone()
                    and db.execute('SELECT 1 FROM users LIMIT 1').fetchone())


class SessionStore:
    def __init__(self, data, accounts):
        self.path = Path(data) / 'web-access.sqlite3'
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
                if accounts is not None:
                    db.executemany('INSERT INTO users VALUES (?,?,?,?,?,?,1)',
                                   ((name, salt, digest, op.admin, op.all_regions, json.dumps(sorted(op.regions)))
                                    for name, (op, salt, digest) in accounts.items()))
                else:
                    db.execute("INSERT INTO users SELECT email,salt,hash,1,1,'[]',1 FROM local_admin")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    def needs_setup(self):
        with self.connect() as db:
            return db.execute('SELECT 1 FROM users LIMIT 1').fetchone() is None

    def create_admin(self, email, password):
        email = email.strip().casefold()
        if len(email) > 254 or not EMAIL.fullmatch(email):
            raise ValueError('Введите адрес электронной почты')
        salt, value = new_hash(password)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
                raise PermissionError('Администратор уже создан. Войдите в свою учётную запись.')
            db.execute("INSERT INTO users VALUES (?,?,?,1,1,'[]',1)", (email, salt, value))
        return Operator(email, admin=True, all_regions=True)

    def account(self, db, name):
        row = db.execute('''SELECT u.salt,u.hash,u.admin,u.all_regions,u.regions,COALESCE(p.full_name,'')
            FROM users u LEFT JOIN user_profiles p ON p.login=u.login WHERE u.login=? AND u.enabled=1''',
                         (name,)).fetchone()
        if row:
            salt, digest, admin, all_regions, regions, full_name = row
            return Operator(name, frozenset(json.loads(regions)), bool(admin), bool(all_regions), full_name), salt, digest
        return None

    def users(self):
        with self.connect() as db:
            return [{'login': name, 'admin': bool(admin), 'all_regions': bool(all_regions),
                     'regions': json.loads(regions), 'enabled': bool(enabled), 'full_name': full_name}
                    for name, admin, all_regions, regions, enabled, full_name in db.execute(
                        '''SELECT u.login,u.admin,u.all_regions,u.regions,u.enabled,COALESCE(p.full_name,'')
                           FROM users u LEFT JOIN user_profiles p ON p.login=u.login ORDER BY u.login''')]

    def set_full_name(self, login, value):
        if not isinstance(value, str) or len(value) > 150:
            raise ValueError('Укажите фамилию и имя, отчество — при наличии (до 150 символов)')
        parts = value.split()
        if len(parts) < 2 or not all(part.replace('-', '').replace("'", '').replace('’', '').isalpha()
                                    for part in parts):
            raise ValueError('Укажите фамилию и имя, отчество — при наличии')
        name = ' '.join(parts)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            record = self.account(db, login)
            if not record or record[0].admin:
                raise PermissionError('Заполнение ФИО доступно оператору')
            if record[0].full_name and record[0].full_name != name:
                raise ValueError('ФИО уже сохранено')
            db.execute('INSERT OR IGNORE INTO user_profiles VALUES (?,?)', (login, name))

    def save_user(self, data, allowed_regions):
        name = data.get('login')
        if not isinstance(name, str):
            raise ValueError('Укажите логин или электронную почту')
        name = name.strip().casefold()
        if len(name) > 254 or not (LOGIN.fullmatch(name) or EMAIL.fullmatch(name)):
            raise ValueError('Укажите логин или электронную почту')
        admin, all_regions, enabled = (data.get(key) for key in ('admin', 'all_regions', 'enabled'))
        if not all(isinstance(value, bool) for value in (admin, all_regions, enabled)):
            raise ValueError('Укажите роль и состояние пользователя')
        regions = data.get('regions')
        if not isinstance(regions, list) or not all(isinstance(code, str) and code in allowed_regions for code in regions):
            raise ValueError('Выберите регионы из справочника')
        regions = json.dumps(sorted(set(regions)))
        password = data.get('password', '')
        if not isinstance(password, str):
            raise ValueError('Введите пароль')
        credentials = new_hash(password) if password else None
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT salt,hash,admin,all_regions,regions,enabled FROM users WHERE login=?',
                                  (name,)).fetchone()
            if previous is None and not credentials:
                raise ValueError('Введите пароль для нового пользователя')
            if previous and previous[2] and previous[5] and not (admin and enabled):
                if not db.execute('SELECT 1 FROM users WHERE admin=1 AND enabled=1 AND login<>?', (name,)).fetchone():
                    raise ValueError('Нельзя отключить или изменить роль последнего администратора')
            updated = (*(credentials or previous[:2]), admin, all_regions, regions, enabled)
            if updated != previous:
                db.execute('INSERT OR REPLACE INTO users VALUES (?,?,?,?,?,?,?)', (name, *updated))
                db.execute('DELETE FROM sessions WHERE login=?', (name,))
        return name

    def change_password(self, name, current, password):
        if not isinstance(current, str) or not isinstance(password, str) or len(current) > 256:
            raise ValueError('Введите текущий и новый пароли')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            record = self.account(db, name)
            if not record or not hmac.compare_digest(password_hash(current, record[1]), record[2]):
                raise PermissionError('Текущий пароль неверен')
            db.execute('UPDATE users SET salt=?,hash=? WHERE login=?', (*new_hash(password), name))
            db.execute('DELETE FROM sessions WHERE login=?', (name,))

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
