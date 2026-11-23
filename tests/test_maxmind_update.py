from base64 import b64encode
import builtins
from email.utils import formatdate
import fcntl
import hashlib
import io
from pathlib import Path
import tarfile
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from goaccess_custom import cli, maxmind_update as mm, reports


class Response(io.BytesIO):
    def __init__(self, data=b'', headers=None):
        super().__init__(data)
        self.headers = headers or {}


def archive(name, contents):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:gz') as tar:
        member = tarfile.TarInfo(name)
        member.size = len(contents)
        tar.addfile(member, io.BytesIO(contents))
    return output.getvalue()


class FakeDownloads:
    def __init__(self):
        self.calls = []
        self.stamp = {e: 1760000000 for e in mm.EDITIONS}
        self.archives = {}
        self.checksums = {}
        for edition in mm.EDITIONS:
            self.release(edition)

    def release(self, edition, data=None, name=None):
        self.stamp[edition] += 86400
        contents = data if data is not None else f'{edition}:{self.stamp[edition]}'.encode()
        blob = archive(name or f'{edition}_20251010/{edition}.mmdb', contents)
        self.archives[edition] = blob
        self.checksums[edition] = hashlib.sha256(blob).hexdigest().encode()

    def open(self, edition, suffix, method='GET'):
        self.calls.append((edition, suffix, method))
        if method == 'HEAD':
            return Response(headers={'Last-Modified': formatdate(self.stamp[edition], usegmt=True)})
        return Response(self.checksums[edition] if suffix.endswith('.sha256') else self.archives[edition])


@pytest.fixture
def downloads(monkeypatch):
    def database(path):
        text = Path(path).read_text()
        edition, epoch = text.split(':')
        reader = MagicMock()
        reader.metadata.return_value = SimpleNamespace(database_type=edition, build_epoch=int(epoch))
        reader.__enter__.return_value = reader
        return reader

    monkeypatch.setattr(mm.maxminddb, 'open_database', database)
    return FakeDownloads()


def files(directory):
    return {p.name:p.read_bytes() for p in directory.glob('*.mmdb')}


def test_fresh_then_unchanged_and_one_new_release(tmp_path, downloads):
    assert mm.refresh(tmp_path, downloads) == mm.CHECK_INTERVAL
    assert set(p.name for p in tmp_path.iterdir()) == {
        'GeoLite2-City.mmdb', 'GeoLite2-ASN.mmdb', '.maxmind-refresh.lock'}
    before = files(tmp_path)
    downloads.calls.clear()
    mm.refresh(tmp_path, downloads)
    assert downloads.calls == []  # persisted schedule across invocations
    assert mm.update_databases(tmp_path, downloads) is False
    assert [call[2] for call in downloads.calls] == ['HEAD', 'HEAD']
    downloads.release('GeoLite2-ASN')
    downloads.calls.clear()
    assert mm.update_databases(tmp_path, downloads)
    after = files(tmp_path)
    assert before['GeoLite2-City.mmdb'] == after['GeoLite2-City.mmdb']
    assert before['GeoLite2-ASN.mmdb'] != after['GeoLite2-ASN.mmdb']
    assert {e for e, _, method in downloads.calls if method == 'GET'} == {'GeoLite2-ASN'}


@pytest.mark.parametrize('failure', ['checksum', 'wrong-edition', 'missing-member', 'downgrade', 'transport'])
def test_failure_of_second_download_preserves_all_files(tmp_path, downloads, failure, monkeypatch):
    mm.update_databases(tmp_path, downloads)
    before = files(tmp_path)
    downloads.release('GeoLite2-City')
    asn = 'GeoLite2-ASN'
    downloads.release(asn)
    if failure == 'checksum':
        downloads.checksums[asn] = b'0' * 64
    elif failure == 'wrong-edition':
        downloads.release(asn, data=b'GeoLite2-City:1800000000')
    elif failure == 'missing-member':
        downloads.release(asn, name='../other-file')
    elif failure == 'downgrade':
        downloads.release(asn, data=b'GeoLite2-ASN:1')
    else:
        opened = downloads.open

        def interrupted(edition, suffix, method='GET'):
            if edition == asn and suffix == 'tar.gz' and method == 'GET':
                raise OSError('transfer interrupted')
            return opened(edition, suffix, method)
        monkeypatch.setattr(downloads, 'open', interrupted)
    with pytest.raises((ValueError, OSError)):
        mm.refresh(tmp_path, downloads)
    assert files(tmp_path) == before
    assert not list(tmp_path.glob('*.part'))
    downloads.calls.clear()
    assert 0 < mm.refresh(tmp_path, downloads) <= mm.RETRY_INTERVAL
    assert not downloads.calls


def test_concurrent_update_and_restart_after_partial(tmp_path, downloads):
    with (tmp_path / '.maxmind-refresh.lock').open('w') as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert mm.refresh(tmp_path, downloads) == 60
        assert not downloads.calls
    (tmp_path / '.GeoLite2-City.mmdb.part').write_bytes(b'interrupted')
    assert mm.refresh(tmp_path, downloads) == mm.CHECK_INTERVAL
    assert len(files(tmp_path)) == 2
    assert not list(tmp_path.glob('*.part'))


def test_invalid_mmdb_rejected_by_real_reader(tmp_path):
    with pytest.raises(mm.maxminddb.InvalidDatabaseError):
        mm.verified_database(FakeDownloads(), 'GeoLite2-City', tmp_path / 'candidate')


def test_authorization_only_on_official_request(monkeypatch):
    client = mm.Downloads('test-account', 'test-password')
    requests = []
    monkeypatch.setattr(client.opener, 'open', lambda req, timeout: requests.append(req))
    client.open('GeoLite2-City', 'tar.gz', 'HEAD')
    req, = requests
    assert req.full_url == 'https://download.maxmind.com/geoip/databases/GeoLite2-City/download?suffix=tar.gz'
    assert req.get_header('Authorization') == 'Basic ' + b64encode(b'test-account:test-password').decode()
    target = 'https://' + mm.STORAGE + '/example?signed=fake'
    redirected = mm.SignedDownloadRedirect().redirect_request(req, None, 302, '', {}, target)
    assert redirected.get_method() == 'HEAD'
    assert redirected.full_url == target and not redirected.header_items()
    for target in ['http://' + mm.STORAGE + '/x', 'https://other.invalid/x', 'https://me@' + mm.STORAGE + '/x']:
        with pytest.raises(ValueError):
            mm.SignedDownloadRedirect().redirect_request(req, None, 302, '', {}, target)


@pytest.mark.parametrize('values', [{}, {'MAXMIND_ACCOUNT_ID':'test-account'},
                                    {'MAXMIND_LICENSE_KEY':'test-password'},
                                    {'MAXMIND_ACCOUNT_ID':'test-account', 'MAXMIND_LICENSE_KEY':'test-password'}])
def test_previous_image_can_start_without_updater(values, monkeypatch, capsys):
    original = builtins.__import__
    calls = []
    def old_image(name, *args, **kwargs):
        if name == 'maxmind_update':
            calls.append(name)
            raise ModuleNotFoundError(name='goaccess_custom.maxmind_update')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', old_image)
    with patch.object(cli.threading, 'Thread') as worker:
        cli.start_geoip_updates(values, threading.Event())
        worker.assert_not_called()
    assert bool(calls) == (len(values) == 2)
    output = capsys.readouterr().out
    assert 'test-account' not in output and 'test-password' not in output
    assert bool(output) == bool(values)


def test_background_start_and_safe_failure(tmp_path, monkeypatch, capsys):
    entered = threading.Event()
    finish = threading.Event()
    done = threading.Event()
    def blocked(*args):
        entered.set()
        finish.wait(3)
        done.set()
    monkeypatch.setattr(mm, 'refresh', blocked)
    stop = threading.Event()
    cli.start_geoip_updates({'MAXMIND_ACCOUNT_ID':'id','MAXMIND_LICENSE_KEY':'key',
                             'GOACCESS_GEOIP_DIR':str(tmp_path)}, stop)
    assert entered.wait(1) and not done.is_set()
    stop.set()
    finish.set()
    assert done.wait(1)
    def fail(*args):
        raise OSError('https://sensitive.example/?signed=secret')
    monkeypatch.setattr(mm, 'refresh', fail)
    stop = MagicMock()
    stop.is_set.side_effect = [False, True]
    mm.run(tmp_path, 'id', 'key', stop)
    stop.wait.assert_called_once_with(mm.RETRY_INTERVAL)
    assert capsys.readouterr().out.strip() == 'GeoLite2 refresh failed; retry in one hour'


def test_country_reader_prefers_city_and_respects_explicit_custom_database(tmp_path):
    default = tmp_path / 'dbip-country-lite.mmdb'
    assert reports.country_database(None, tmp_path) is None
    default.touch()
    assert reports.country_database(None, tmp_path) == default
    city = tmp_path / 'GeoLite2-City.mmdb'
    city.touch()
    assert reports.country_database(str(default), tmp_path) == city
    assert reports.country_database(None, tmp_path) == city
    custom = tmp_path / 'custom.mmdb'
    custom.touch()
    assert reports.country_database(str(custom), tmp_path) == custom
