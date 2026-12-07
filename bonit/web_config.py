"""Validate and stage launch settings without replacing the active configuration."""

import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
import time
from pathlib import Path


ACTIVE = 'server.json'
PENDING = 'server.pending.json'
ERROR = 'server.apply-error.json'


def read(path):
    if not path.is_file():
        return {}
    result = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(result, dict):
        raise ValueError('Некорректный файл параметров сервера')
    return result


def write(path, data):
    fd, filename = tempfile.mkstemp(prefix='.bonit-config-', dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def certificate_matches(cert, host):
    # CPython exposes the parsed X.509 fields used by its TLS tests; the packaged runtime is CPython.
    details = ssl._ssl._test_decode_cert(str(cert))
    now = time.time()
    if not ssl.cert_time_to_seconds(details['notBefore']) <= now <= ssl.cert_time_to_seconds(details['notAfter']):
        raise ValueError('Срок действия сертификата ещё не начался или истёк')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        domains = [value.lower() for kind, value in details.get('subjectAltName', ()) if kind == 'DNS']
        if host not in domains and '*.' + host.partition('.')[2] not in domains:
            raise ValueError('Имя сервера должно быть указано в сертификате')
    else:
        if not any(kind == 'IP Address' and ipaddress.ip_address(value) == address
                   for kind, value in details.get('subjectAltName', ())):
            raise ValueError('IP-адрес сервера должен быть указан в сертификате')


def candidate(data, active, current_port):
    network = data.get('enabled')
    if not isinstance(network, bool):
        raise ValueError('Выберите режим работы')
    try:
        port = int(data.get('port'))
    except (ValueError, TypeError):
        raise ValueError('Укажите порт от 1 до 65535') from None
    if isinstance(data.get('port'), bool) or not 1 <= port <= 65535:
        raise ValueError('Укажите порт от 1 до 65535')
    result = {key: value for key, value in active.items()
              if key not in {'bind', 'port', 'hosts', 'tls_cert', 'tls_key'}}
    result.update(bind='127.0.0.1', port=port, hosts=[])
    if network:
        if data.get('confirm_network') is not True:
            raise ValueError('Подтвердите открытие доступа по HTTPS')
        host = str(data.get('host', '')).strip().lower()
        if not re.fullmatch(r'(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*', host):
            raise ValueError('Укажите DNS-имя или IPv4-адрес сервера')
        if host == 'localhost' or host.startswith('127.') or host == '0.0.0.0':
            raise ValueError('Укажите сетевое имя или адрес, доступный операторам')
        cert = Path(str(data.get('cert', '')))
        key = Path(str(data.get('key', '')))
        if not all(path.is_absolute() and path.is_file() for path in (cert, key)):
            raise ValueError('Укажите абсолютные пути к сертификату и ключу на сервере')
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key, password=lambda: '')
            certificate_matches(cert, host)
        except (OSError, ssl.SSLError):
            raise ValueError('Не удалось открыть сертификат и ключ. Проверьте формат PEM и соответствие пары.') from None
        result.update(bind='0.0.0.0', hosts=[host], tls_cert=str(cert), tls_key=str(key))
    if port != current_port:
        with socket.socket() as test:
            try:
                test.bind((result['bind'], port))
            except OSError:
                raise ValueError('Этот порт недоступен. Выберите другой.') from None
    return result


def address(config):
    host = (config.get('hosts') or ['127.0.0.1'])[0]
    scheme = 'https' if config.get('tls_cert') else 'http'
    return f"{scheme}://{host}:{config.get('port', 8765)}"
