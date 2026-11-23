"""Refresh the licensed City and ASN files in the shared GeoIP directory."""
import base64
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

import maxminddb



EDITIONS = ('GeoLite2-City', 'GeoLite2-ASN')
ORIGIN = 'download.maxmind.com'
STORAGE = 'mm-prod-geoip-databases.a2649acb697e2c09b632799562c076f2.r2.cloudflarestorage.com'
CHECK_INTERVAL = 12 * 3600
RETRY_INTERVAL = 3600
MAX_BYTES = 512 * 1024 * 1024


class SignedDownloadRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (target.scheme != 'https' or target.hostname not in {ORIGIN, STORAGE}
                or target.port not in (None, 443) or target.username is not None):
            raise ValueError('Unexpected database download location')
        # Signed object URLs are self-authorizing. Never copy any original headers.
        return Request(newurl, method=req.get_method())


class Downloads:
    def __init__(self, account, license_key):
        auth = base64.b64encode(f'{account}:{license_key}'.encode()).decode('ascii')
        self.authorization = 'Basic ' + auth
        self.opener = build_opener(SignedDownloadRedirect())

    def open(self, edition, suffix, method='GET'):
        url = f'https://{ORIGIN}/geoip/databases/{edition}/download?suffix={suffix}'
        request = Request(url, method=method)
        request.add_unredirected_header('Authorization', self.authorization)
        return self.opener.open(request, timeout=45)


def verified_database(downloads, edition, destination):
    with downloads.open(edition, 'tar.gz.sha256') as response:
        checksum = response.read(4097)
    fields = checksum.split()
    if len(checksum) > 4096 or not fields or not re.fullmatch(rb'[a-fA-F0-9]{64}', fields[0]):
        raise ValueError('Invalid archive checksum')
    with tempfile.TemporaryFile(dir=destination.parent) as archive:
        digest = hashlib.sha256()
        with downloads.open(edition, 'tar.gz') as response:
            while chunk := response.read(1024 * 1024):
                if archive.tell() + len(chunk) > MAX_BYTES:
                    raise ValueError('Database archive exceeds size limit')
                archive.write(chunk)
                digest.update(chunk)
        if digest.hexdigest().encode() != fields[0].lower():
            raise ValueError('Database archive checksum mismatch')
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode='r:gz') as bundle:
            members = [m for m in bundle if m.name.rsplit('/', 1)[-1] == edition + '.mmdb']
            if len(members) != 1 or not members[0].isreg() or not 0 < members[0].size <= MAX_BYTES:
                raise ValueError('Database archive lacks the expected regular file')
            # Copy only this member to our own filename. Archive paths never reach the filesystem.
            with bundle.extractfile(members[0]) as source, destination.open('xb') as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
    return database_epoch(destination, edition)


def database_epoch(path, edition):
    with maxminddb.open_database(str(path)) as database:
        meta = database.metadata()
        if meta.database_type != edition or meta.build_epoch <= 0:
            raise ValueError('Unexpected MMDB edition or build date')
        database.get('1.1.1.1')
        return meta.build_epoch


def installed_epoch(path, edition):
    if path.is_file():
        try:
            return database_epoch(path, edition)
        except (maxminddb.InvalidDatabaseError, OSError, ValueError):
            pass
    return 0


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def update_databases(directory, downloads):
    staged = {}
    try:
        for edition in EDITIONS:
            output = directory / (edition + '.mmdb')
            part = directory / ('.' + output.name + '.part')
            part.unlink(missing_ok=True)  # Recover a partial download after a process exit.
            with downloads.open(edition, 'tar.gz', method='HEAD') as response:
                stamp = parsedate_to_datetime(response.headers['Last-Modified']).timestamp()
            previous = installed_epoch(output, edition)
            if previous and output.stat().st_mtime == stamp:
                continue
            downloaded = verified_database(downloads, edition, part)
            if downloaded < previous:
                raise ValueError('Downloaded database predates the installed edition')
            os.utime(part, (stamp, stamp))
            staged[part] = output
        # Both editions have been checked. Each reader can open a complete file
        # throughout promotion, including a reader using a previous inode.
        for part, output in staged.items():
            part.replace(output)
        if staged:
            sync_dir(directory)
        return bool(staged)
    finally:
        for edition in EDITIONS:
            (directory / ('.' + edition + '.mmdb.part')).unlink(missing_ok=True)


def refresh(directory, downloads):
    # The same inode supplies an advisory lock and a persistent next-check time.
    with (directory / '.maxmind-refresh.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 60
        now = time.time()
        remaining = os.fstat(lock.fileno()).st_mtime - now
        if remaining > 0:
            return min(CHECK_INTERVAL, remaining)
        os.utime(lock.fileno(), (now, now + RETRY_INTERVAL))
        if update_databases(directory, downloads):
            print('GeoLite2 databases updated', flush=True)
        os.utime(lock.fileno(), (now, now + CHECK_INTERVAL))
        return CHECK_INTERVAL


def run(directory, account, license_key, stop):
    downloads = Downloads(account, license_key)
    while not stop.is_set():
        try:
            delay = refresh(directory, downloads)
        except Exception:
            # Exceptions can contain authenticated URLs. Report only a fixed message.
            print('GeoLite2 refresh failed; retry in one hour', flush=True)
            delay = RETRY_INTERVAL
        stop.wait(delay)
