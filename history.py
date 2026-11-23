#!/usr/bin/env python3
"""Import retained site history and publish consistent, private GoAccess generations."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
from html import escape
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import tomllib

from goaccess_custom.history_store import database, ingest

AI = ('GPTBot', 'OAI-SearchBot', 'ChatGPT-User', 'ClaudeBot', 'Claude-SearchBot',
      'Claude-User', 'anthropic-ai', 'PerplexityBot', 'Perplexity-User',
      'Google-Extended', 'CCBot', 'Bytespider', 'Amazonbot', 'Applebot-Extended',
      'meta-externalagent', 'meta-externalfetcher')
AI_RE = re.compile('|'.join(map(re.escape, AI)), re.I)
MONITOR = re.compile(r'uptimerobot|uptime[ -]?kuma|blackbox.exporter|kube-probe|healthchecks\.io|better uptime|pingdom|statuscake|googlehc', re.I)
MONITOR_PATHS = {'/health', '/healthz', '/readyz', '/livez', '/metrics'}
LOG_FORMAT = '{"ts":"%x","ip":"%h","host":"%v","proto":"%H","method":"%m","uri":"%U","ua":"%u","ref":"%R","size":"%b","duration":"%T","status":"%s"}'
PANELS = ('VIRTUAL_HOSTS', 'REFERRERS', 'REFERRING_SITES', 'KEYPHRASES', 'GEO_LOCATION',
          'OS', 'BROWSERS', 'STATUS_CODES', 'NOT_FOUND', 'ASN')
MODES = ('all', 'humans')
PATTERNS = ('access*.json*', 'live-access*.json*', 'history-after-cloudflare.json',
            'access*.log*', 'live-access*.log*')


class CountMismatch(RuntimeError):
    """The restored GoAccess checkpoints did not consume the expected rows."""


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def mirror(cfg, private):
    remote = private / 'oracle'
    remote.mkdir(exist_ok=True)
    # A replaced/rotated active file is updated using rsync's delta transfer into
    # a temporary file. Keep rotations already copied if retention removes them.
    ssh = shlex.join(['ssh', '-oBatchMode=yes', '-oConnectTimeout=10',
                      '-oServerAliveInterval=15', '-oServerAliveCountMax=3',
                      '-i', str(Path(cfg['ssh_key']).expanduser())])
    paths = ['caddy-logs', 'goaccess-history/logs', f"goaccess-data/sites/{cfg['site']}/logs"]
    files = []
    for source in paths:
        dest = remote / source
        dest.mkdir(parents=True, exist_ok=True)
        subprocess.run(['rsync', '-rtz', '--timeout=120', '-e', ssh,
                        *['--include=' + p for p in PATTERNS], '--exclude=*',
                        cfg['ssh_host'] + ':' + cfg['oracle_runtime'] + '/' + source + '/',
                        str(dest) + '/'], check=True)
        files.extend(log_files(dest))
    if not any(path.parent == remote / 'caddy-logs' and path.name == 'live-access.json' for path in files):
        raise RuntimeError('No mirrored Oracle live log')
    subprocess.run(['rsync', '-rt', '-e', ssh,
                    cfg['ssh_host'] + ':' + cfg['oracle_runtime'] + '/log-cutover.json',
                    str(remote / 'log-cutover.json')], check=True)
    return files


def log_files(directory):
    return sorted({p for pattern in PATTERNS for p in directory.glob(pattern) if p.is_file()})


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec='seconds')


def cp_path(path, volume):
    return str(Path('/data') / path.relative_to(volume))


def atomic_link(path, target):
    pending = path.with_name('.' + path.name + '.next')
    pending.unlink(missing_ok=True)
    pending.symlink_to(target)
    pending.replace(path)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def monitoring_agent(ua, configured_agents):
    return bool(MONITOR.search(ua)) or ua.casefold() in configured_agents


def prepare_inputs(con, stage, after, configured_agents):
    counts = dict.fromkeys(MODES, 0)
    with (stage / 'all.log').open('w') as out, (stage / 'humans.log').open('w') as filtered:
        for ts, path, status, record in con.execute(
                'SELECT ts,path,status,record FROM events WHERE included=1 AND id>? ORDER BY id', (after,)):
            row = json.loads(record)
            row.update(ts=str(int(ts)), uri=path.replace('\\', '%5C'), status=status)
            # Omit missing optional values in the GoAccess projection.
            # Keep original records in the ledger, including unusual methods.
            if row['method'] == 'UNKNOWN':
                del row['method']
            # The installed GoAccess build reads fixed-length lines. Preserve
            # distinct very long fields with an explicit abbreviation and hash.
            for key in ('uri', 'ua', 'ref', 'host'):
                value = row[key]
                if len(json.dumps(value)) > 900:
                    row[key] = value[:100] + '[shortened-' + hashlib.sha256(value.encode()).hexdigest()[:16] + ']'
            line = json.dumps(row, separators=(',', ':')) + '\n'
            out.write(line)
            counts['all'] += 1
            if path not in MONITOR_PATHS and not monitoring_agent(row['ua'], configured_agents) and not AI_RE.search(row['ua']):
                filtered.write(line)
                counts['humans'] += 1
    return counts


def native_report(cfg, volume, stage, previous, mode, excludes, geo):
    db = stage / mode
    if previous:
        shutil.copytree(previous / mode, db)
    else:
        db.mkdir()
    command = ['podman', 'exec', '--env', 'TZ=UTC', cfg['container'], 'goaccess',
               '--no-global-config', '--no-progress', '--no-term-resolver',
               '--date-format=%s', '--time-format=%s', '--log-format=' + LOG_FORMAT,
               '--no-query-string', '--no-strict-status', '--num-tests=0',
               '--html-report-title=' + cfg['title'] + ' | ' + mode.title(),
               '--persist', '--db-path=' + cp_path(db, volume),
               '--browsers-file=' + cp_path(stage / 'browsers.list', volume),
               '--invalid-requests=' + cp_path(stage / (mode + '.invalid'), volume),
               '--output=' + cp_path(stage / ('report-' + mode + '.html'), volume),
               '--output=' + cp_path(stage / (mode + '.json'), volume)]
    command.extend('--enable-panel=' + p for p in PANELS)
    command.extend('--geoip-database=/geoip/' + name for name in geo)
    if previous:
        command.append('--restore')
    if mode == 'humans':
        command += ['--ignore-crawlers', '--ignore-status=404']
        command.extend('--exclude-ip=' + ip for ip in excludes)
    source = stage / (mode + '.log')
    if source.stat().st_size:
        command.append('--log-file=' + cp_path(source, volume))
    elif not previous:
        raise RuntimeError('No initial ' + mode + ' input records')
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    if result.returncode:
        # GoAccess diagnostics can contain logged paths or request lines.
        raise RuntimeError('GoAccess ' + mode + ' exited ' + str(result.returncode))
    report = json.loads((stage / (mode + '.json')).read_text())
    g = report['general']
    stats = {k: g[k] for k in ('start_date', 'end_date', 'valid_requests', 'failed_requests',
                               'unique_visitors', 'excluded_hits', 'total_requests')}
    return stats


def aggregate(con, cfg):
    ai = {}
    for ua, n in con.execute("SELECT json_extract(record,'$.ua') AS ua,count(*) FROM events WHERE included=1 GROUP BY ua"):
        m = AI_RE.search(ua)
        if m:
            name = next(a for a in AI if a.lower() == m[0].lower())
            ai[name] = ai.get(name, 0) + n
    asns = con.execute("""SELECT json_extract(record,'$.asn') AS asn,count(*) AS n FROM events
                          WHERE included=1 AND asn IS NOT NULL GROUP BY asn ORDER BY n DESC,asn LIMIT 10""").fetchall()
    targets = {}
    for path in cfg['targets']:
        targets[path] = dict(con.execute('SELECT status,count(*) FROM events WHERE included=1 AND path=? GROUP BY status', (path,)))
    edge = 'edge=1 AND included=0'
    count, start, end = con.execute('SELECT count(*),min(ts),max(ts) FROM events WHERE ' + edge).fetchone()
    layer = dict(hits=count, start=utc(start) if count else None, end=utc(end) if count else None,
                 statuses=dict(con.execute('SELECT status,count(*) FROM events WHERE ' + edge + ' GROUP BY status')),
                 cache=dict(con.execute("SELECT coalesce(json_extract(record,'$.cache'),'unknown'),count(*) FROM events WHERE " + edge + ' GROUP BY 1')))
    layer['targets'] = {path: dict(con.execute('SELECT status,count(*) FROM events WHERE ' + edge +
                                               ' AND path=? GROUP BY status', (path,))) for path in cfg['targets']}
    return {'ai': ai, 'edge_asns': asns, 'targets': targets, 'edge_layer': layer}


def add_overview(path, mode, metrics):
    def table(title, columns, rows):
        cells = ''.join('<tr>' + ''.join('<td>' + escape(str(c)) + '</td>' for c in r) + '</tr>' for r in rows)
        return ('<h3>' + title + '</h3><table class="table table-bordered"><thead><tr>' +
                ''.join('<th>' + c + '</th>' for c in columns) + '</tr></thead><tbody>' + cells + '</tbody></table>')
    s = metrics['reports'][mode]
    content = ['<section id="full-history" class="container-fluid"><h2>' + mode.title() + ' traffic</h2>',
               '<div role="navigation"><a href="report-all.html">All traffic</a> · <a href="report-humans.html">Human-filtered traffic</a> · <a href="index.html">Site dashboard</a></div>',
               '<p>Generated ' + escape(metrics['generated_at']) + ' UTC. ' + str(s['valid_requests']) +
               ' requests accepted by GoAccess. ' + str(s['failed_requests']) + ' parser rejections.</p>']
    if mode == 'all':
        content += [table('Tracked requests', ('Path', 'Hits', '404s'),
                          [(p, sum(counts.values()), counts.get(404, 0)) for p, counts in metrics['targets'].items()]),
                    table('AI crawlers and assistants by declared user agent', ('User agent', 'Hits'),
                          sorted(metrics['ai'].items(), key=lambda i: -i[1])),
                    table('Top observed edge ASNs before cutover', ('ASN', 'Edge requests'), metrics['edge_asns'])]
        layer = metrics['edge_layer']
        content += ['<h3>Cloudflare edge after cutover · separate measurement</h3><p>' +
                    str(layer['hits']) + ' edge requests, ' + escape(str(layer['start'])) + ' to ' +
                    escape(str(layer['end'])) + '. Excluded from the primary total. Edge observations include redirects, cache hits and requests also seen at the origin.</p>',
                    table('Edge response statuses', ('Status', 'Edge hits'), sorted(layer['statuses'].items())),
                    table('Edge cache outcomes', ('Cache status', 'Edge hits'), sorted(layer['cache'].items())),
                    table('Tracked requests at the edge', ('Path', 'Edge hits', 'Edge 404s'),
                          [(p, sum(counts.values()), counts.get(404, 0)) for p, counts in layer['targets'].items()]),
                    '<details><summary>Input coverage (UTC)</summary>',
                    table('Physical input files, including overlapping copies', ('Source file', 'Lines', 'Earliest', 'Latest'),
                          metrics['sources']), '</details>']
    else:
        content.append('<p>Excludes recognized crawlers, AI user agents, configured owner addresses, health checks and all 404 responses. A visitor is a GoAccess daily unique.</p>')
    content.append('<p>Geolocation database: ' + escape(', '.join(metrics['geo']) or 'unavailable') +
                   '. Search terms are unavailable where referrer queries were stripped upstream.</p></section>')
    html = path.read_text()
    match = re.search(r"<main\b[^>]*\bid=['\"]panels['\"]", html, re.I)
    if match is None:
        raise RuntimeError('GoAccess output missing panels container')
    path.write_text(html[:match.start()] + ''.join(content) + html[match.start():])


def generate(con, cfg, volume, private, excludes, geo, rebuild=False):
    high, = con.execute('SELECT max(id) FROM events').fetchone()
    total, start, end = con.execute('SELECT count(*),min(ts),max(ts) FROM events WHERE included=1').fetchone()
    current = private / 'current'
    old = json.loads((current / 'metrics.json').read_text()) if current.exists() else {}
    geo_dir = Path(cfg['geo_dir']).expanduser().resolve()
    geo_files = [(str(geo_dir / name), (geo_dir / name).stat().st_mtime_ns) for name in geo]
    settings = [excludes, geo_files, cfg['targets'], cfg.get('monitor_agents', [])]
    policy = hashlib.sha256(Path(__file__).read_bytes() + json.dumps(settings).encode()).hexdigest()
    compatible = not rebuild and old.get('policy') == policy
    stage = Path(tempfile.mkdtemp(prefix='gen-', dir=private))
    try:
        after = old['high'] if compatible else 0
        added = prepare_inputs(con, stage, after, {ua.casefold() for ua in cfg.get('monitor_agents', [])})
        (stage / 'browsers.list').write_text(''.join(a + '\tCrawlers\n' for a in AI))
        metrics = dict(high=high, events=total, start=utc(start), end=utc(end),
                       policy=policy, geo=geo, generated_at=utc(datetime.now(timezone.utc).timestamp()),
                       ingestion='restore' if compatible else 'full', reports={}, **aggregate(con, cfg))
        metrics['sources'] = []
        for source, n, oldest, newest in con.execute('SELECT path,rows,oldest,newest FROM sources ORDER BY path'):
            path = Path(source)
            if path.is_relative_to(private / 'oracle'):
                label = 'Oracle / ' + str(path.relative_to(private / 'oracle'))
            elif path.is_relative_to(volume):
                label = 'ucore volume / ' + path.name
            else:
                label = 'ucore legacy / ' + path.name
            metrics['sources'].append([label, n, utc(oldest), utc(newest)])
        for mode in MODES:
            stats = native_report(cfg, volume, stage, current if compatible else None, mode, excludes, geo)
            expected = added[mode] + (old['reports'][mode]['total_requests'] if compatible else 0)
            if stats['total_requests'] != expected:
                raise CountMismatch(f'{mode} processed {stats["total_requests"]} lines, expected {expected}')
            metrics['reports'][mode] = stats
            if mode == 'all' and stats['valid_requests'] + stats['failed_requests'] != total:
                raise CountMismatch(f"GoAccess accounted for {stats['valid_requests']} valid + {stats['failed_requests']} invalid of {total} events")
            if mode == 'humans' and stats['valid_requests'] > metrics['reports']['all']['valid_requests']:
                raise RuntimeError('Human-filtered request count exceeds full report')
            add_overview(stage / ('report-' + mode + '.html'), mode, metrics)
            (stage / (mode + '.json')).unlink()
            (stage / (mode + '.log')).unlink()
        (stage / 'browsers.list').unlink()
        (stage / 'metrics.json').write_text(json.dumps(metrics, indent=2) + '\n')
        # Complete both databases, both HTML files and their single watermark before
        # switching the pointer. Nothing from an interrupted generation is restored.
        for root, dirs, files in os.walk(stage, topdown=False):
            for name in files:
                with open(Path(root) / name, 'rb') as handle:
                    os.fsync(handle.fileno())
            fsync_dir(root)
        atomic_link(current, stage.name)
        fsync_dir(private)
        for mode in MODES:
            dest = volume / 'report' / ('report-' + mode + '.html')
            atomic_link(dest, os.path.relpath(current / dest.name, dest.parent))
        fsync_dir(volume / 'report')
        for item in private.glob('gen-*'):
            if item != stage:
                shutil.rmtree(item)
        return {k: metrics[k] for k in ('generated_at', 'events', 'start', 'end', 'ingestion', 'reports')}
    finally:
        if current.resolve() != stage:
            shutil.rmtree(stage, ignore_errors=True)


def run(cfg, args):
    volume = Path(capture('podman', 'volume', 'inspect', '--format', '{{.Mountpoint}}', cfg['volume']))
    private = volume / 'sites' / cfg['site'] / 'history'
    if args.since:
        since = datetime.fromisoformat(args.since)
        if since.tzinfo is None or not args.path:
            raise ValueError('--since requires a UTC offset and at least one --path')
        with (private / 'lock').open('r') as lock, closing(sqlite3.connect(
                (private / 'traffic.sqlite').as_uri() + '?mode=ro', uri=True)) as con:
            fcntl.flock(lock, fcntl.LOCK_SH)
            published = json.loads((private / 'current' / 'metrics.json').read_text())
            for path in args.path:
                filters = 'included=? AND path=? AND ts>=? AND id<=?'
                params = [int(args.layer == 'primary'), path, since.timestamp(), published['high']]
                if args.layer == 'edge':
                    filters += ' AND edge=1'
                if args.host:
                    filters += " AND lower(json_extract(record,'$.host'))=?"
                    params.append(args.host.lower())
                counts = dict(con.execute('SELECT status,count(*) FROM events WHERE ' + filters +
                                          ' GROUP BY status', params))
                print(json.dumps({'path': path, 'host': args.host, 'layer': args.layer, 'since': args.since,
                                  'published_at': published['generated_at'], 'through': published['edge_layer']['end'] if args.layer == 'edge' else published['end'],
                                  'hits': sum(counts.values()), 'status': counts}))
        return
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (private / 'lock').open('a') as lock, closing(database(private / 'traffic.sqlite')) as con:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sources = mirror(cfg, private)
        local = Path(cfg['local_logs']).expanduser()
        journal = volume / 'sites' / cfg['site'] / 'logs/access-cloudflare.json'
        if not journal.is_file() or not local.is_dir():
            raise RuntimeError('Missing configured local source')
        sources = sorted(set(sources + log_files(local) + [journal]), key=lambda p: ('cloudflare' not in p.name, str(p)))
        network = ipaddress.ip_network(cfg['oracle_proxy_network'])
        cutoff = json.loads((private / 'oracle/log-cutover.json').read_text())['cloudflare_last_timestamp']
        con.execute('CREATE TABLE IF NOT EXISTS cutover (watermark REAL PRIMARY KEY)')
        with con:
            con.execute('INSERT OR IGNORE INTO cutover VALUES(?)', (cutoff,))
            if con.execute('SELECT count(*) FROM cutover').fetchone()[0] != 1:
                raise RuntimeError('Source watermark changed; historical layer assignment needs review')
        lines = 0
        for source in sources:
            lines += ingest(con, source, cutoff, network if source.parent.name == 'caddy-logs' else None)
        exclusions = capture('podman','exec',cfg['container'],'printenv','GOACCESS_EXCLUDE_IPS')
        ips = set(exclusions.split(','))
        for line in Path(cfg['ignored_ips']).expanduser().read_text().splitlines():
            ips.add(line.partition('#')[0].strip())
        excludes = sorted(value.strip() for value in ips if value.strip())
        geo_dir = Path(cfg['geo_dir']).expanduser()
        geo = [p for p in ('GeoLite2-City.mmdb','GeoLite2-ASN.mmdb') if (geo_dir / p).is_file()]
        if 'GeoLite2-City.mmdb' not in geo and (geo_dir / 'dbip-country-lite.mmdb').is_file():
            geo.append('dbip-country-lite.mmdb')
        try:
            summary = generate(con, cfg, volume, private, excludes, geo)
        except CountMismatch:
            # The native parser also tracks file inodes. Recover if a recycled
            # batch inode was interpreted as an already-processed source.
            summary = generate(con, cfg, volume, private, excludes, geo, rebuild=True)
        print(json.dumps(dict(lines_read=lines, source_files=len(sources), **summary)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    parser.add_argument('--since')
    parser.add_argument('--host')
    parser.add_argument('--layer', choices=['primary','edge'], default='primary')
    parser.add_argument('--path', action='append')
    args = parser.parse_args()
    os.umask(0o077)
    run(tomllib.loads(args.config.read_text()), args)
