"""Render the same GoAccess report and visitor details for every configured site."""
from collections import Counter
from datetime import datetime, timezone
import glob
import gzip
import hashlib
import heapq
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import maxminddb
from user_agents import parse

from .config import csv, enabled

LOG_FORMAT = '{"ts":"%x.%^","request":{"client_ip":"%h","proto":"%H","method":"%m","host":"%v","uri":"%U"},"user_agent":"%u","referer":"%R","duration":"%T","size":"%b","status":"%s"}'
ASSETS = Path(__file__).resolve().parents[1] / 'assets'


def add_favicon(html):
    html = re.sub(rb'\s*<link\b(?=[^>]*\brel\s*=\s*[\x22\x27](?:shortcut\s+)?icon[\x22\x27])[^>]*>', b'', html, flags=re.I)
    icon = b'\n<link rel="icon" type="image/svg+xml" href="/assets/goaccess.svg">'
    return re.sub(rb'(<head\b[^>]*>)', lambda match: match[0] + icon, html, count=1, flags=re.I)


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('wb' if isinstance(content, bytes) else 'w', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def json_write(path, value):
    atomic(path, json.dumps(value, ensure_ascii=True, allow_nan=False) + '\n')


def records(site, data):
    journal = data / 'sites' / site['id'] / 'logs/access-cloudflare.json'
    paths = {journal} if journal.exists() else set()
    for pattern in site['caddy']:
        paths.update(Path(name) for name in glob.glob(pattern) if Path(name).is_file())
    seen = set()
    for path in sorted(paths):
        with (gzip.open(path, 'rt') if path.suffix == '.gz' else path.open()) as stream:
            for line in stream:
                if not line.endswith('\n'):
                    continue  # An active writer may not have committed its last line yet.
                try:
                    row = json.loads(line)
                    if path != journal and row.get('source') == 'cloudflare':
                        continue  # Retained Cloudflare history has its own migrated journal.
                    request = row['request']
                    request['client_ip'] = request.get('client_ip') or request['remote_ip']
                    request['uri'] = str(request.get('uri', '/')).split('?', 1)[0].split('#', 1)[0]
                    request['host'] = request.get('host', '')
                    request['proto'] = request.get('proto', 'HTTP/1.1')
                    row.update(ts=float(row['ts']), status=int(row.get('status', 0)),
                               size=int(row.get('size', 0)), duration=float(row.get('duration', 0)),
                               user_agent=row.get('user_agent') or '-',
                               referer=str(row.get('referer') or '-').split('?', 1)[0].split('#', 1)[0])
                except (ValueError, KeyError, TypeError):
                    continue
                digest = row.get('event_id') or hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
                if digest not in seen:
                    seen.add(digest)
                    yield row


def request_kind(path, site):
    for kind in ('mcp', 'api'):
        if any(path == prefix or path.startswith(prefix.rstrip('/') + '/') for prefix in site[kind + '_paths']):
            return kind
    return 'web'


def visitor(row, kind, geo):
    request = row['request']
    ip = request['client_ip']
    country = str(row.get('cloudflare', {}).get('ClientCountry') or '').upper()
    if not country and geo:
        try:
            country = (geo.get(ip) or {}).get('country', {}).get('iso_code', '')
        except ValueError:
            pass
    ua = parse(row['user_agent'])
    return {'ts': row['ts'], 'at': datetime.fromtimestamp(row['ts'], timezone.utc).isoformat(),
            'kind': kind, 'type': 'Crawler' if ua.is_bot else 'Visitor', 'ip': ip,
            'country': country or '??', 'browser': (ua.browser.family + ' ' + ua.browser.version_string).strip(), 'os': (ua.os.family + ' ' + ua.os.version_string).strip(),
            'user_agent': row['user_agent'], 'path': request['uri'],
            'method': request['method'], 'status': row['status']}


def render_site(site, values, data, geo=None, force=False):
    report = data / 'report' / site['path']
    report.mkdir(parents=True, exist_ok=True)
    state = data / 'sites' / site['id']
    state.mkdir(parents=True, exist_ok=True)
    ignored = set(csv(values.get('GOACCESS_EXCLUDE_IPS')))
    limit = int(values.get('GOACCESS_VISITOR_LIMIT', '100'))
    if not 1 <= limit <= 10000:
        raise ValueError('GOACCESS_VISITOR_LIMIT must be 1-10000')
    now = datetime.now(timezone.utc)
    totals, recent, routes = Counter(), Counter(), Counter()
    latest = []
    digest = hashlib.sha256(json.dumps([site, {k:v for k,v in values.items() if k.startswith('GOACCESS_')}], sort_keys=True).encode())
    with tempfile.TemporaryDirectory(dir=state) as temporary:
        source = Path(temporary) / 'goaccess.jsonl'
        archive = Path(temporary) / 'archive.json'
        count = archive_count = 0
        with source.open('w') as output, archive.open('w') as export:
            export.write('{"entries":[\n')
            for row in records(site, data):
                text = json.dumps(row, ensure_ascii=True, allow_nan=False)
                export.write((',' if archive_count else '') + text + '\n')
                archive_count += 1
                if row['request']['client_ip'] in ignored:
                    continue
                kind = request_kind(row['request']['uri'], site)
                totals[kind] += 1
                if now.timestamp() - 86400 <= row['ts'] < now.timestamp():
                    recent[kind] += 1
                routes[(kind, row['request']['method'], row['request']['uri'], row['status'])] += 1
                heapq.heappush(latest, (row['ts'], count, row, kind))
                if len(latest) > limit:
                    heapq.heappop(latest)
                output.write(text + '\n')
                digest.update(text.encode())
                count += 1
            export.write('],"entries_count":' + str(archive_count) + '}\n')
        visitors = [visitor(row, kind, geo) for _, _, row, kind in sorted(latest, reverse=True)]
        summary = {'site': site['name'], 'generated_at': now.isoformat(), 'total': dict(totals),
                   'last_24h': dict(recent), 'visitors': visitors,
                   'routes': [{'kind': k, 'method': m, 'path': p, 'status': s, 'requests': n}
                              for (k,m,p,s),n in routes.most_common()],
                   'country_flags': enabled(values.get('GOACCESS_COUNTRY_FLAGS', '1')),
                   'refresh_seconds': int(values.get('GOACCESS_REFRESH_SECONDS', '30'))}
        if geo:
            digest.update(str(geo.metadata().build_epoch).encode())
        fingerprint = digest.hexdigest()
        summary['revision'] = fingerprint
        marker = state / 'report.sha256'
        changed = force or not (report / 'index.html').exists() or not marker.exists() or marker.read_text() != fingerprint
        if changed:
            if count:
                result_path = Path(temporary) / 'index.html'
                command = ['goaccess', '--no-global-config', '--no-progress', '--no-term-resolver',
                           '--log-file=' + str(source), '--date-format=%s', '--time-format=%s',
                           '--log-format=' + LOG_FORMAT, '--agent-list', '--http-method=yes',
                           '--no-query-string', '--html-report-title=' + site['name'],
                           '--html-custom-js=/assets/dashboard.js', '--output=' + str(result_path)]
                if geo:
                    command += ['--geoip-database=' + values['GOACCESS_GEOIP_DB']]
                keep = int(values.get('GOACCESS_KEEP_DAYS', '7'))
                if keep > 0:
                    command += ['--keep-last=' + str(keep)]
                result = subprocess.run(command, capture_output=True, timeout=300)
                if result.returncode:
                    raise RuntimeError('GoAccess report generation failed (exit ' + str(result.returncode) + ')')
                atomic(report / 'index.html', add_favicon(result_path.read_bytes()))
            else:
                atomic(report / 'index.html', add_favicon(b'<!doctype html><html lang="en"><head><meta charset="utf-8">'
                       b'<meta name="viewport" content="width=device-width,initial-scale=1">'
                       b'<title>GoAccess</title></head><body><h1>No traffic recorded yet</h1>'
                       b'<div id="panels"></div><script src="/assets/dashboard.js"></script></body></html>'))
            archive_next = report / 'caddy-access-log.next'
            shutil.copyfile(archive, archive_next)
            archive_next.chmod(0o644)
            archive_next.replace(report / 'caddy-access-log.json')
            atomic(marker, fingerprint)
        json_write(report / 'summary.json', summary)
        json_write(report / 'recent-visitors.json', {'generated_at': summary['generated_at'], 'visitors': visitors})
        for pattern in site['extras']:
            for name in glob.glob(pattern):
                path = Path(name)
                if path.name in {'demo-stats.json', 'demo-events.json'} and path.is_file():
                    json_write(report / path.name, json.loads(path.read_text()))
    return {'site': site['id'], 'events': count, 'report_updated': changed}


def country_database(configured, directory):
    fallback = Path(configured) if configured else Path(directory) / 'dbip-country-lite.mmdb'
    if fallback.name == 'dbip-country-lite.mmdb':
        city = fallback.with_name('GeoLite2-City.mmdb')
        if city.is_file():
            return city
    return fallback if fallback.is_file() else None


def render(values, sites, data, force=False):
    root = data / 'report'
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ASSETS, root / 'assets', dirs_exist_ok=True)
    json_write(root / 'sites.json', [{'name': site['name'], 'path': '/' + site['path'] + ('/' if site['path'] else '')} for site in sites])
    geo_path = country_database(values.get('GOACCESS_GEOIP_DB'), values.get('GOACCESS_GEOIP_DIR') or '/geoip')
    geo = maxminddb.open_database(str(geo_path)) if geo_path else None
    if geo:
        values = {**values, 'GOACCESS_GEOIP_DB': str(geo_path)}
    try:
        return [render_site(site, values, data, geo, force=force) for site in sites]
    finally:
        if geo:
            geo.close()
