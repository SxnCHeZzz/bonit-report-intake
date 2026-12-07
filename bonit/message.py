import re
from email import policy
from email.parser import BytesHeaderParser, BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit


from .filenames import mime_name


CLOUD_HOSTS = {
    'yadi.sk', 'disk.yandex.ru', 'disk.yandex.com', 'cloud.mail.ru',
    'mega.nz', 'drive.google.com', 'dropmefiles.com', 'cloud.armgs.team',
}
URL = re.compile(r'https?://[^\s<>"\']+', re.I)
FILE_LINK = re.compile(r'(?i)(?:\.(?:zip|rar|7z|pdf|xlsx?|csv|mdb|fdb)(?:$|[?#])|/(?:download|sharing|files?)/)')


def web_link(value):
    if not value or len(value) > 4000 or any(c in value for c in '\\\r\n\t'):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in {'http', 'https'} and parts.hostname and not parts.username:
            return parts
    except ValueError:
        pass
    return None


class MessageHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.links = []
        self.anchor = None
        self.hidden = set()
        self.quoted = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'head'}:
            self.hidden.add(tag)
        if tag == 'blockquote':
            self.quoted += 1
        if self.hidden:
            return
        if tag in {'p', 'div', 'br', 'li', 'blockquote'}:
            self.text.append('\n')
        if tag == 'a':
            attrs = dict(attrs)
            url = attrs.get('href')
            if not self.quoted and web_link(url):
                self.anchor = (url, (attrs.get('class') or '').split(), [])

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)
            if self.anchor:
                self.anchor[2].append(data)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)
        if tag == 'blockquote' and self.quoted:
            self.quoted -= 1
        if tag == 'a' and self.anchor:
            url, classes, chunks = self.anchor
            self.links.append((url, classes, ' '.join(''.join(chunks).split())))
            self.anchor = None


def eml_received(raw):
    headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    for header in headers.get_all('Received', []):
        _, separator, date = str(header).rpartition(';')
        if not separator:
            continue
        try:
            received = parsedate_to_datetime(date.strip())
        except (ValueError, TypeError, OverflowError):
            continue
        if received.utcoffset() is not None:
            return received.isoformat()
    return ''


def parse_email(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    links, files, bodies = {}, [], []

    def add_link(url, name='', size=None):
        parsed = web_link(url)
        if not parsed:
            return
        if name or url not in links:
            links[url] = {'url': url, 'domain': parsed.hostname, 'name': mime_name(name), 'size': size}

    def visit(part, section):
        filename = mime_name(part.get_filename() or '')
        media = part.get_content_type()
        if media == 'message/rfc822':
            forwarded = part.get_payload()
            if isinstance(forwarded, list) and forwarded:
                files.append((section, filename or 'Пересланное письмо.eml', forwarded[0].as_bytes()))
            return
        if part.is_multipart():
            for n, child in enumerate(part.iter_parts(), 1):
                visit(child, f'{section}.{n}')
            return
        cloud_part = filename and filename.casefold() == 'narod_attachment_links.html'
        if media in {'text/plain', 'text/html'} and (cloud_part or not filename and part.get_content_disposition() != 'attachment'):
            text = part.get_payload(decode=True) or b''
            try:
                content = text[:512_000].decode(part.get_content_charset() or 'utf-8', 'replace')
            except LookupError:
                content = text[:512_000].decode('utf-8', 'replace')
            if media == 'text/html':
                html = MessageHTML()
                html.feed(content)
                for url, classes, label in html.links:
                    if cloud_part or 'narod-attachment' in classes:
                        size = re.fullmatch(r'(.+?) \((\d{1,15})\)', label)
                        add_link(url, size[1] if size else label, int(size[2]) if size else None)
                    elif urlsplit(url).hostname in CLOUD_HOSTS or FILE_LINK.search(url):
                        add_link(url)
                content = ''.join(html.text)
            if not cloud_part:
                bodies.append(content)
                current = []
                if media == 'text/plain':
                    for line in content.splitlines():
                        if re.match(r'^\s*(?:-{2,}\s*(?:original message|исходное сообщение)|.*написал[а]?\s*:\s*$)', line, re.I):
                            break
                        if not line.lstrip().startswith('>'):
                            current.append(line)
                for url in URL.findall('\n'.join(current)):
                    url = url.rstrip('.,);')
                    parsed = web_link(url)
                    if parsed and (parsed.hostname in CLOUD_HOSTS or FILE_LINK.search(url)):
                        add_link(url)
            return
        if part.get_content_disposition() == 'inline' and media.startswith('image/'):
            return
        if filename or part.get_content_disposition() == 'attachment':
            files.append((section, filename or f'Вложение {section}', part.get_payload(decode=True) or b''))

    visit(message, '1')
    return {
        'subject': str(message.get('Subject', '')), 'sender': str(message.get('From', '')),
        'sent': str(message.get('Date', '')), 'message_id': str(message.get('Message-ID', '')),
        'body': '\n\n'.join(dict.fromkeys(bodies))[:200_000],
        'links': list(links.values()), 'files': files,
    }
