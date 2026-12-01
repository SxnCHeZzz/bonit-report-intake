import imaplib
import threading
import unittest
from contextlib import contextmanager
from email.message import EmailMessage
from unittest.mock import patch

from bonit import imap


class ImapTests(unittest.TestCase):
    def test_search_and_fetch_are_read_only_and_respect_existing_uid(self):
        mail = EmailMessage()
        mail['Subject'] = 'Отчёт за 2025'
        mail.set_content('Данные')
        raw = mail.as_bytes()
        selected, fetched, ingested, progress = [], [], [], []

        class Connection:
            def list(self):
                return 'OK', [b'() "/" "Reporting"', b'() "/" "Reporting/One"', b'() "/" "Unrelated"']
            def select(self, folder, readonly):
                selected.append((folder, readonly))
                return 'OK', [b'2']
            def response(self, name):
                return name, [b'42']
            def uid(self, command, *args):
                if command == 'SEARCH':
                    self.assert_args = args
                    return 'OK', [b'11 12']
                assert command == 'FETCH'
                fetched.append(args)
                if 'RFC822.SIZE' in args[1]:
                    return 'OK', [f'1 (UID 12 RFC822.SIZE {len(raw)} INTERNALDATE "04-Feb-2026 10:00:00 +0300")'.encode()]
                assert args[1] == f'(UID BODY.PEEK[]<0.{len(raw)}>)'
                return 'OK', [(b'2 (UID 13 BODY[]<0> {50}', b'wrong'), (b'1 (UID 12 BODY[]<0> {50}', raw)]

        @contextmanager
        def connect(_profile, _secret):
            yield Connection()

        class Register:
            def known_origins(self, prefix):
                return {prefix + '11'}

            def ingest(self, data, origin, **kwargs):
                ingested.append((data, origin, kwargs))

        profile = {'host': 'imap.example.test', 'port': 993, 'login': 'test', 'folder': 'Reporting',
                   'descendants': True}
        with patch.object(imap, 'connection', connect):
            self.assertEqual(imap.synchronize(profile, '', Register(), progress.append, threading.Event()),
                             (2, 0, []))
        self.assertEqual(selected, [(b'"Reporting"', True), (b'"Reporting/One"', True)] * 2)
        self.assertIsNone(progress[0].total)
        measured = [(entry.done, entry.total) for entry in progress if entry.total is not None]
        self.assertTrue(all(total == 4 for _, total in measured))
        self.assertEqual([x[0] for x in measured], sorted(x[0] for x in measured))
        self.assertEqual(measured[-1], (4, 4))
        self.assertTrue(all(call[0] == '12' for call in fetched))
        self.assertTrue(all(item[0] == raw and item[1].endswith(':42:12') for item in ingested))

    def test_fetch_does_not_accept_another_letters_literal(self):
        class Connection:
            def uid(self, *_):
                return 'OK', [(b'1 (UID 121 BODY[]<0> {3}', b'abc')]

        with self.assertRaises(imaplib.IMAP4.abort):
            imap.read_message(Connection(), '12', 3, threading.Event())
