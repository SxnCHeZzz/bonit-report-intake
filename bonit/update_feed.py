"""Verify Bonit's signed public release feed and stage complete installers."""

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path


REPOSITORY = "SxnCHeZzz/bonit-report-intake"
INSTALLER_NAME = "Bonit-Setup-x64.exe"
MANIFEST_NAME = "Bonit-Update.json"
SIGNATURE_NAME = "Bonit-Update.sig"

_API_HOSTS = frozenset({"api.github.com"})
_ASSET_HOSTS = frozenset({
    "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
})
_RELEASE_URL = f"https://github.com/{REPOSITORY}/releases"
_KEY_PATH = Path(__file__).with_name("update-key.pem")
_VERSION_RE = re.compile(
    r"(?P<core>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))"
    r"(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_SHA256_RE = re.compile(r"[a-fA-F0-9]{64}")
_MANIFEST_FIELDS = {"format", "repository", "version", "installer", "sha256", "size", "prerelease"}
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_PAGE_SIZE = 30
_MAX_PAGES = 2
_MAX_SIGNED_CANDIDATES = 8
_API_LIMIT = 4 * 1024 * 1024
_MANIFEST_LIMIT = 16 * 1024
_SIGNATURE_LIMIT = 512
_INSTALLER_LIMIT = 1024 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_CHECK_SECONDS = 35
_DOWNLOAD_SECONDS = 300
_IO_TIMEOUT = 8


class UpdateFeedError(RuntimeError):
    """A safe message for the administrator."""


@dataclass(frozen=True)
class UpdateOffer:
    version: str
    tag: str
    prerelease: bool
    sha256: str
    size: int
    installer_url: str
    release_url: str
    notes: str = ""


class _ManualRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        pass

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _semver(version):
    from packaging.version import Version

    match = _VERSION_RE.fullmatch(version) if len(version) <= 128 else None
    if match is None:
        raise ValueError("Invalid version")
    identifiers = match["pre"].split(".") if match["pre"] else []
    ordered = []
    for identifier in identifiers:
        if identifier.isdecimal():
            if len(identifier) > 1 and identifier.startswith("0"):
                raise ValueError("Invalid prerelease identifier")
            ordered.append((0, int(identifier)))
        else:
            ordered.append((1, identifier))
    return Version(match["core"]), not identifiers, tuple(ordered)


def _tag_version(tag):
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise ValueError("Invalid release tag")
    return _semver(tag[1:])


def _asset_url(tag, name):
    return f"{_RELEASE_URL}/download/{urllib.parse.quote(tag, safe='')}/{name}"


def _checked_url(url, hosts):
    if len(url) <= 8192 and all(ord(char) > 32 and char != "\\" for char in url):
        try:
            parts = urllib.parse.urlsplit(url)
            if (
                parts.scheme == "https"
                and parts.hostname in hosts
                and parts.port in (None, 443)
                and parts.username is None
                and parts.password is None
                and not parts.fragment
            ):
                return parts
        except ValueError:
            pass
    raise UpdateFeedError("Недопустимый адрес загрузки обновления.")


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise UpdateFeedError("Истекло время ожидания ответа GitHub.")
    return remaining


def _chunks(response, limit, deadline, *, size=None):
    content_length = response.headers.get("Content-Length")
    if content_length is not None:
        if not re.fullmatch(r"[0-9]{1,12}", content_length):
            raise UpdateFeedError("Некорректный размер ответа GitHub.")
        declared = int(content_length)
        if declared > limit or (size is not None and declared != size):
            raise UpdateFeedError("Размер ответа GitHub выходит за допустимые пределы.")
    total = 0
    while True:
        _remaining(deadline)
        chunk = response.read1(min(_CHUNK_SIZE, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise UpdateFeedError("Размер ответа GitHub выходит за допустимые пределы.")
        yield chunk
    if size is not None and total != size:
        raise UpdateFeedError("Установщик скачан не полностью.")


def _unique_json_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _load_public_key(path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    with path.open("rb") as source:
        pem = source.read(2049)
    if len(pem) > 2048:
        raise ValueError("Oversized public key")
    key = serialization.load_pem_public_key(pem)
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("Expected an Ed25519 public key")
    return key


def _verify_manifest(key, manifest, signature, tag, prerelease):
    from cryptography.exceptions import InvalidSignature

    try:
        key.verify(base64.b64decode(signature.strip(), validate=True), manifest)
        data = json.loads(manifest.decode("utf-8"), object_pairs_hook=_unique_json_fields)
    except (InvalidSignature, ValueError, RecursionError):
        raise UpdateFeedError("Подпись или манифест обновления повреждены.") from None
    if (
        not isinstance(data, dict)
        or data.keys() != _MANIFEST_FIELDS
        or type(data["format"]) is not int
        or data["format"] != 1
        or data["repository"] != REPOSITORY
        or data["version"] != tag
        or data["installer"] != INSTALLER_NAME
        or data["prerelease"] is not prerelease
        or not isinstance(data["sha256"], str)
        or not _SHA256_RE.fullmatch(data["sha256"])
        or type(data["size"]) is not int
        or not 0 < data["size"] <= _INSTALLER_LIMIT
    ):
        raise UpdateFeedError("Манифест не соответствует выпуску Bonit.")
    return data["sha256"].lower(), data["size"]


def _notes(release):
    body = release.get("body")
    if not isinstance(body, str):
        return ""
    return "".join(char for char in body[:4000] if char.isprintable() or char in "\n\t")


class ReleaseFeed:
    def __init__(self, *, public_key_path: Path | None = None):
        self._public_key_path = Path(public_key_path) if public_key_path is not None else _KEY_PATH

    def _key(self):
        from cryptography.exceptions import UnsupportedAlgorithm

        try:
            return _load_public_key(self._public_key_path)
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
            raise UpdateFeedError("В сборке отсутствует действующий ключ проверки обновлений.") from None

    @property
    def trusted(self) -> bool:
        try:
            self._key()
        except (ImportError, UpdateFeedError):
            return False
        return True

    def _open(self, url, hosts, deadline):
        opener = urllib.request.build_opener(_ManualRedirect())
        headers = {"User-Agent": "Bonit-Update", "Accept-Encoding": "identity"}
        if hosts == _API_HOSTS:
            headers.update({
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            })
        for _attempt in range(5):
            _checked_url(url, hosts)
            request = urllib.request.Request(url, headers=headers)
            try:
                response = opener.open(request, timeout=min(_IO_TIMEOUT, _remaining(deadline)))
            except urllib.error.HTTPError as error:
                with error:
                    location = error.headers.get("Location")
                    if error.code not in _REDIRECT_CODES or not location:
                        raise UpdateFeedError(f"GitHub вернул ошибку HTTP {error.code}.") from None
                if len(location) > 8192 or any(ord(char) <= 32 or char == "\\" for char in location):
                    raise UpdateFeedError("Недопустимый адрес перенаправления GitHub.")
                try:
                    url = urllib.parse.urljoin(url, location)
                except ValueError:
                    raise UpdateFeedError("Недопустимый адрес перенаправления GitHub.") from None
                continue
            if response.status != 200:
                response.close()
                raise UpdateFeedError("GitHub вернул неполный ответ.")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                response.close()
                raise UpdateFeedError("Неизвестный формат ответа GitHub.")
            return response
        raise UpdateFeedError("Слишком много перенаправлений от GitHub.")

    def _read(self, url, hosts, limit, deadline):
        try:
            with self._open(url, hosts, deadline) as response:
                return b"".join(_chunks(response, limit, deadline))
        except (OSError, http.client.HTTPException):
            raise UpdateFeedError("Не удалось получить ответ от GitHub.") from None

    def _candidates(self, current, channel, deadline):
        candidates = []
        for page in range(1, _MAX_PAGES + 1):
            url = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page={_PAGE_SIZE}&page={page}"
            data = self._read(url, _API_HOSTS, _API_LIMIT, deadline)
            try:
                releases = json.loads(data.decode("utf-8"))
            except (ValueError, RecursionError):
                raise UpdateFeedError("GitHub вернул некорректный список выпусков.") from None
            if not isinstance(releases, list) or len(releases) > _PAGE_SIZE:
                raise UpdateFeedError("GitHub вернул некорректный список выпусков.")
            for release in releases:
                if not isinstance(release, dict) or release.get("draft") is not False:
                    continue
                tag = release.get("tag_name")
                try:
                    version = _tag_version(tag)
                except ValueError:
                    continue
                prerelease = release.get("prerelease")
                if (
                    type(prerelease) is bool
                    and version > current
                    and (version[1] or prerelease)
                    and (channel == "preview" or not prerelease)
                ):
                    candidates.append((version, release))
            if len(releases) < _PAGE_SIZE:
                break
        return sorted(candidates, key=lambda candidate: candidate[0], reverse=True)

    def _check_release(self, key, release, deadline):
        tag = release["tag_name"]
        prerelease = release["prerelease"]
        names = {INSTALLER_NAME, MANIFEST_NAME, SIGNATURE_NAME}
        assets = release.get("assets")
        if not isinstance(assets, list):
            return None
        relevant = [
            asset for asset in assets
            if isinstance(asset, dict) and isinstance(asset.get("name"), str) and asset["name"] in names
        ]
        found = {asset["name"] for asset in relevant}
        if not found.intersection({MANIFEST_NAME, SIGNATURE_NAME}):
            return None
        if found != names or len(relevant) != len(names):
            raise UpdateFeedError("В выпуске Bonit отсутствуют файлы для проверки обновления.")
        for asset in relevant:
            url = asset.get("browser_download_url")
            expected = _asset_url(tag, asset["name"])
            if (
                asset.get("state") != "uploaded"
                or not isinstance(url, str)
                or urllib.parse.unquote(url) != urllib.parse.unquote(expected)
            ):
                raise UpdateFeedError("Не удалось подтвердить адрес файлов выпуска Bonit.")
        manifest = self._read(_asset_url(tag, MANIFEST_NAME), _ASSET_HOSTS, _MANIFEST_LIMIT, deadline)
        signature = self._read(_asset_url(tag, SIGNATURE_NAME), _ASSET_HOSTS, _SIGNATURE_LIMIT, deadline)
        digest, size = _verify_manifest(key, manifest, signature, tag, prerelease)
        installer = next(asset for asset in relevant if asset["name"] == INSTALLER_NAME)
        if type(installer.get("size")) is not int or installer["size"] != size:
            raise UpdateFeedError("Размер установщика не соответствует подписанному манифесту.")
        return UpdateOffer(
            tag[1:],
            tag,
            prerelease,
            digest,
            size,
            _asset_url(tag, INSTALLER_NAME),
            f"{_RELEASE_URL}/tag/{urllib.parse.quote(tag, safe='')}",
            _notes(release),
        )

    def check(self, current_version: str, channel: str) -> UpdateOffer | None:
        if channel not in {"stable", "preview"}:
            raise UpdateFeedError("Неизвестный канал обновлений.")
        if not isinstance(current_version, str):
            raise UpdateFeedError("Не удалось определить текущую версию Bonit.")
        try:
            key = self._key()
            current = _semver(current_version.removeprefix("v"))
        except ImportError:
            raise UpdateFeedError("Компоненты проверки обновлений отсутствуют в сборке.") from None
        except ValueError:
            raise UpdateFeedError("Не удалось определить текущую версию Bonit.") from None
        deadline = time.monotonic() + _CHECK_SECONDS
        invalid = 0
        last_error = None
        for _version, release in self._candidates(current, channel, deadline):
            try:
                offer = self._check_release(key, release, deadline)
            except UpdateFeedError as error:
                invalid += 1
                last_error = error
                if invalid >= _MAX_SIGNED_CANDIDATES:
                    break
            else:
                if offer is not None:
                    return offer
        if last_error is not None:
            raise last_error
        return None

    def download(
        self, offer: UpdateOffer, directory: Path, *, progress: Callable[[int], None] | None = None,
    ) -> Path:
        if offer.installer_url != _asset_url(offer.tag, INSTALLER_NAME):
            raise UpdateFeedError("Недопустимый адрес загрузки обновления.")
        directory = Path(directory)
        pending = None
        destination = directory / INSTALLER_NAME
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(directory).free < offer.size:
                raise UpdateFeedError("Недостаточно места для скачивания установщика Bonit.")
            deadline = time.monotonic() + _DOWNLOAD_SECONDS
            digest = hashlib.sha256()
            received = percent = 0
            if progress is not None:
                progress(percent)
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as target:
                pending = Path(target.name)
                with self._open(offer.installer_url, _ASSET_HOSTS, deadline) as response:
                    for chunk in _chunks(response, offer.size, deadline, size=offer.size):
                        digest.update(chunk)
                        target.write(chunk)
                        received += len(chunk)
                        completed = min(99, received * 100 // offer.size)
                        if progress is not None and completed != percent:
                            percent = completed
                            progress(percent)
                if digest.hexdigest() != offer.sha256:
                    raise UpdateFeedError("Контрольная сумма установщика не совпадает с манифестом.")
                target.flush()
                os.fsync(target.fileno())
            pending.replace(destination)
        except (OSError, http.client.HTTPException):
            raise UpdateFeedError("Не удалось скачать или сохранить установщик Bonit.") from None
        finally:
            if pending is not None:
                with suppress(OSError):
                    pending.unlink(missing_ok=True)
        if progress is not None:
            progress(100)
        return destination


def verify_installer(path: Path, offer: UpdateOffer) -> None:
    digest = hashlib.sha256()
    remaining = offer.size
    try:
        with Path(path).open("rb") as source:
            while remaining:
                chunk = source.read(min(_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
            if remaining or source.read(1) or digest.hexdigest() != offer.sha256:
                raise UpdateFeedError("Скачанный установщик изменён или повреждён.")
    except OSError:
        raise UpdateFeedError("Не удалось прочитать скачанный установщик Bonit.") from None


def build_manifest(installer: Path, tag: str, prerelease: bool) -> bytes:
    """Create the exact bytes that the release pipeline signs."""
    version = _tag_version(tag)
    if type(prerelease) is not bool or not (prerelease or version[1]):
        raise ValueError("A prerelease tag must use prerelease=true")
    installer = Path(installer)
    if installer.name != INSTALLER_NAME:
        raise ValueError(f"Expected {INSTALLER_NAME}")
    with installer.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        if not 0 < size <= _INSTALLER_LIMIT:
            raise ValueError("Installer size is out of bounds")
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    data = {
        "format": 1,
        "repository": REPOSITORY,
        "version": tag,
        "installer": INSTALLER_NAME,
        "sha256": digest,
        "size": size,
        "prerelease": prerelease,
    }
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
