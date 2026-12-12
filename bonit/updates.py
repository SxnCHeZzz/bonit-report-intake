"""Administrator-facing update policy and graceful server shutdown."""

import os
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

from . import __version__, update_transaction as transaction
from .update_feed import ReleaseFeed, verify_installer


CHECK_INTERVAL = 6 * 60 * 60
DRAIN_TIMEOUT = 15 * 60
NOTICE_BEFORE_SHUTDOWN = 4
INSTALL_PHASES = {'downloading', 'draining', *transaction.IN_PROGRESS}
OPERATOR_MESSAGES = {
    'draining': 'Сервер готовится к обновлению. Текущие операции завершаются.',
    'queued': 'Сервер останавливается для обновления.',
    'backup': 'Сервер обновляется. Сохраняется резервная копия.',
    'installing': 'Сервер обновляется.',
    'verifying': 'Проверяется запуск обновлённого сервера.',
    'rolling_back': 'Сервер возвращается к предыдущей версии.',
    'restarted': 'Сервер снова доступен.',
    'failed': 'Обновление сервера завершилось с ошибкой.',
}


class UpdateManager:
    def __init__(self, server, *, trial=False):
        self.server = server
        self.data = server.data
        self.feed = ReleaseFeed()
        self.supported = os.name == 'nt' and getattr(sys, 'frozen', False)
        self.trusted = self.feed.trusted
        self.settings_path = transaction.directory(self.data) / 'settings.json'
        self.settings = transaction.read_json(self.settings_path)
        self.channel = self.settings.get('channel', 'stable')
        self.offer = None
        self.phase = 'idle'
        self.message = ''
        self.progress = None
        self.changed = threading.Condition()
        self.active_requests = 0
        self.maintenance = trial
        self.task = None
        self.stopped = threading.Event()
        self.scheduler = None

    @property
    def installing(self):
        return self.phase in INSTALL_PHASES

    def start(self):
        if not (self.supported and self.trusted):
            return
        self.scheduler = threading.Thread(target=self._schedule, name='Bonit update checks', daemon=True)
        self.scheduler.start()

    def _schedule(self):
        if transaction.state(self.data).get('phase') in {'failed', 'restarted'} and self.stopped.wait(5):
            return
        self.check()
        while not self.stopped.wait(CHECK_INTERVAL):
            self.check()

    def close(self):
        self.stopped.set()
        if self.scheduler is not None:
            self.scheduler.join()
        if self.task is not None and self.task is not threading.current_thread():
            self.task.join()

    @contextmanager
    def request(self):
        with self.changed:
            allowed = not self.maintenance
            if allowed:
                self.active_requests += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self.changed:
                    self.active_requests -= 1
                    self.changed.notify_all()

    def _status(self, phase, message='', progress=None):
        with self.changed:
            self.phase, self.message, self.progress = phase, message, progress

    def status(self, admin):
        with self.changed:
            name, message, progress = self.phase, self.message, self.progress
            if self.phase == 'idle' or self.maintenance:
                saved = transaction.state(self.data)
                if saved and (self.phase == 'idle' or saved['phase'] in transaction.IN_PROGRESS):
                    name, message, progress = (saved.get(key) for key in ('phase', 'message', 'progress'))
            maintenance = self.maintenance
            busy = bool(self.task and self.task.is_alive()) or maintenance
            admin_offer = None
            if admin and self.offer is not None:
                admin_offer = {'version': self.offer.version, 'notes': self.offer.notes, 'prerelease': self.offer.prerelease,
                               'dismissed': self.settings.get('dismissed') == self.offer.version}
            if not admin:
                message = OPERATOR_MESSAGES.get(name, '') if maintenance or name in {'restarted', 'failed'} else ''
            return {'current_version': __version__, 'phase': name, 'message': message, 'progress': progress,
                    'busy': busy, 'maintenance': maintenance, 'channel': self.channel, 'supported': self.supported,
                    'trusted': self.trusted, 'available': admin_offer}

    def _start_task(self, phase, target, *args):
        if self.stopped.is_set() or self.maintenance or self.task and self.task.is_alive():
            return False
        self._status(phase)
        self.task = threading.Thread(target=target, args=args, name='Bonit update', daemon=True)
        self.task.start()
        return True

    def check(self):
        with self.changed:
            if not self.supported:
                self._status('idle', 'Автообновление доступно в установке Bonit для Windows.')
            elif not self.trusted:
                self._status('idle', 'В сборку не включён открытый ключ издателя.')
            else:
                self._start_task('checking', self._check, self.channel)

    def _check(self, channel):
        try:
            offer = self.feed.check(__version__, channel)
            with self.changed:
                self.offer = offer
                self._status('available' if offer else 'current',
                             '' if offer else 'Установлена актуальная версия для выбранного канала.')
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            self._status('failed', str(error))

    def select_channel(self, channel):
        if channel not in {'stable', 'preview'}:
            raise ValueError('Выберите стабильный или предварительный канал.')
        with self.changed:
            if self.task and self.task.is_alive():
                raise ValueError('Дождитесь завершения текущей операции обновления.')
            self.settings['channel'] = channel
            transaction.write_json(self.settings_path, self.settings)
            self.channel, self.offer = channel, None
        self.check()

    def later(self, version):
        with self.changed:
            if self.offer is None or self.offer.version != version:
                raise ValueError('Предложение обновилось. Проверьте релизы повторно.')
            self.settings['dismissed'] = version
            transaction.write_json(self.settings_path, self.settings)

    def install(self, version):
        with self.server.lock, self.changed:
            if not self.supported or not self.trusted:
                raise ValueError('В этой сборке автообновление недоступно.')
            if self.offer is None or self.offer.version != version:
                raise ValueError('Проверьте доступную версию повторно.')
            if self.server.restart_requested or not self._start_task('downloading', self._install, self.offer):
                raise ValueError('Уже выполняется проверка, обновление или перезапуск сервера.')

    def _wait_until_quiet(self):
        deadline = time.monotonic() + DRAIN_TIMEOUT
        notice_until = time.monotonic() + NOTICE_BEFORE_SHUTDOWN
        while not self.stopped.is_set():
            with self.changed:
                active = self.active_requests
            if not active and not self.server.mail_busy and time.monotonic() >= notice_until:
                # The maintenance worker observes the gate under these locks.
                if self.server.import_lock.acquire(timeout=0.2):
                    self.server.import_lock.release()
                    return
            if time.monotonic() >= deadline:
                raise TimeoutError('Текущие операции продолжаются. Сервер оставлен в работе.')
            self.stopped.wait(0.1)
        raise RuntimeError('Сервер завершает работу.')

    def _install(self, offer):
        ident = uuid.uuid4().hex
        job = transaction.job_directory(self.data, ident)
        handoff = False
        try:
            self._status('downloading', 'Скачиваем и проверяем установщик.', 0)
            job.mkdir(parents=True, mode=0o700)
            binary = self.feed.download(offer, job, progress=lambda value:
                                        self._status('downloading', 'Скачиваем и проверяем установщик.', value))
            verify_installer(binary, offer)
            with self.changed:
                self.maintenance = True
                self._status('draining', 'Завершаем операции и готовим сервер к обновлению.')
            self._wait_until_quiet()
            app = Path(sys.executable).resolve().parent
            with self.server.lock, self.server.register() as register:
                register.verify_storage()
                plan = {'app': str(app), 'database': str(self.server.registry.database),
                        'storage': str(register.storage), 'identity': register.identity, 'version': offer.version,
                        'sha256': offer.sha256, 'size': offer.size}
            transaction.prepare_runner(self.data, job, plan)
            if self.stopped.is_set():
                raise RuntimeError('Сервер завершает работу.')
            transaction.phase(self.data, ident, 'queued', 'Сервер останавливается для обновления.')
            runner = job / 'previous'
            transaction.spawn(transaction.installed_command(runner, '--update-run', ident), cwd=runner)
            handoff = True
            self.server.shutdown()
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            self._status('failed', str(error))
            with suppress(OSError):
                transaction.phase(self.data, ident, 'failed', str(error))
        finally:
            if not handoff:
                with self.changed:
                    self.maintenance = False
                shutil.rmtree(job, ignore_errors=True)
