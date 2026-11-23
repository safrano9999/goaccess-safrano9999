"""The host and container share these commands; only the host schedules pulls."""
import argparse
from contextlib import contextmanager
import fcntl
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import threading

from .cloudflare import Cloudflare, SyncError, sync
from .config import load
from .reports import json_write, render


@contextmanager
def operation(data):
    data.mkdir(parents=True, exist_ok=True)
    with (data / 'operation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def pull(values, sites, data):
    results = []
    remote = Cloudflare(values) if any(site['prefix'] for site in sites) else None
    try:
        for site in sites:
            try:
                result = (sync(values=values, cfg=site, base=data / 'sites' / site['id'], remote=remote)
                          if site['prefix'] else {'status': 'skipped', 'reason': 'caddy_only'})
                results.append({'site': site['id'], **result})
            except Exception as exc:
                results.append({'site': site['id'], 'status': 'failed', 'error_type': type(exc).__name__,
                                **({'error': str(exc)} if isinstance(exc, SyncError) else {})})
    finally:
        if remote:
            remote.close()
    reports = render(values, sites, data)
    result = {'status': 'failed' if any(r['status'] == 'failed' for r in results) else 'ok',
              'sites': results, 'reports': reports}
    json_write(data / 'last-pull.json', result)
    return result


class ReportsHandler(SimpleHTTPRequestHandler):
    index_pages = ('report-all.html', 'index.html', 'index.htm')

    def list_directory(self, path):
        self.send_error(404)

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Robots-Tag', 'noindex, nofollow')
        super().end_headers()

    def log_message(self, *args):
        pass


def start_geoip_updates(values, stop):
    account = values.get('MAXMIND_ACCOUNT_ID', '').strip()
    key = values.get('MAXMIND_LICENSE_KEY', '').strip()
    if not (account and key):
        if account or key:
            print('GeoLite2 refresh needs both account ID and license key', flush=True)
        return
    # ucore also mounts this CLI into its previous image during rollout.
    try:
        from .maxmind_update import run
    except ModuleNotFoundError as exc:
        if exc.name != __package__ + '.maxmind_update':
            raise
        print('GeoLite2 refresh requires the updated GoAccess image', flush=True)
        return
    directory = Path(values.get('GOACCESS_GEOIP_DIR') or '/geoip')
    threading.Thread(target=run, args=(directory, account, key, stop),
                     name='geoip-refresh', daemon=True).start()


def serve(values, sites, data):
    with operation(data):
        render(values, sites, data)
    server = ThreadingHTTPServer((values.get('GOACCESS_LISTEN_HOST', '127.0.0.1'),
                                 int(values.get('GOACCESS_LISTEN_PORT', '8080'))),
                                partial(ReportsHandler, directory=str(data / 'report')))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stop = threading.Event()
    start_geoip_updates(values, stop)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    print(json.dumps({'status': 'ready', 'sites': [s['id'] for s in sites]}), flush=True)
    try:
        interval = max(5, int(values.get('GOACCESS_REFRESH_SECONDS', '30')))
        while not stop.wait(interval):
            try:
                with operation(data):
                    render(values, sites, data)
            except Exception as exc:
                print(json.dumps({'status': 'render_failed', 'error_type': type(exc).__name__}), flush=True)
    finally:
        server.shutdown()
        server.server_close()
    return {'status': 'stopped'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['serve', 'pull', 'render'], nargs='?', default='serve')
    args = parser.parse_args(argv)
    try:
        values, sites, data = load()
        if args.command == 'serve':
            result = serve(values, sites, data)
        else:
            with operation(data):
                result = (pull(values, sites, data) if args.command == 'pull'
                          else {'status': 'ok', 'reports': render(values, sites, data, force=True)})
        print(json.dumps(result), flush=True)
        return int(result.get('status') == 'failed')
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error_type': type(exc).__name__,
                          **({'error': str(exc)} if isinstance(exc, SyncError) else {})}), flush=True)
        return 1
