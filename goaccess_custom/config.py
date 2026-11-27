"""Read numbered site groups from the shared config.sh environment format."""
import json
import os
from pathlib import Path
import re

from dotenv import dotenv_values


def csv(value):
    return [item.strip() for item in (value or '').split(',') if item.strip()]


def enabled(value):
    return str(value).lower() in {'1', 'true', 'yes', 'on'}


def load(env=None):
    values = dict(os.environ if env is None else env)
    if env is None:
        filename = values.get('GOACCESS_ENV_FILE')
        if filename:
            with Path(filename).open(encoding='utf-8') as stream:
                mounted = dotenv_values(stream=stream, interpolate=False)
            # The mounted file owns site definitions, including removals.
            values = {k: v for k, v in values.items() if not k.startswith('SITE_')}
            values.update(mounted)
        else:
            values = {**dotenv_values('.env', interpolate=False), **values}
    values = {k: v for k, v in values.items() if v is not None}
    sites = []
    for key in sorted(values, key=lambda k: (len(k), k)):
        match = re.fullmatch(r'SITE_NAME(?:_(\d+))?', key)
        if not match or not values[key].strip():
            continue
        suffix = '_' + match[1] if match[1] else ''
        get = lambda field, default='': values.get('SITE_' + field + suffix, default).strip()
        ident = get('ID') or 'site-' + (match[1] or '01')
        path = get('REPORT_PATH').strip('/')
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', ident) or (path and not re.fullmatch(r'[a-zA-Z0-9_-]+', path)):
            raise ValueError('Site ID and report path must use letters, numbers, hyphens or underscores')
        hosts = csv(get('HOSTS'))
        if any(not re.fullmatch(r'[a-zA-Z0-9.-]+', host) for host in hosts):
            raise ValueError('SITE_HOSTS must contain hostnames, without schemes or paths')
        bucket = get('BUCKET', values.get('CLOUDFLARE_BUCKET', ''))
        prefix, job = get('PREFIX'), get('LOGPUSH_JOB')
        if prefix and (not hosts or not bucket or not job):
            raise ValueError('A Cloudflare site requires HOSTS, PREFIX, LOGPUSH_JOB and a bucket')
        for value in (bucket, prefix, job):
            if value and not re.fullmatch(r'[a-zA-Z0-9_/-]+', value):
                raise ValueError('Invalid Cloudflare bucket, prefix or job name')
        since = json.loads(get('HOST_SINCE') or '{}')
        if not isinstance(since, dict) or not set(since) <= set(hosts):
            raise ValueError('SITE_HOST_SINCE must map configured hosts to RFC3339 timestamps')
        sites.append({'id': ident, 'name': values[key].strip(), 'path': path, 'hosts': hosts,
                      'bucket': bucket, 'prefix': prefix, 'job_name': job,
                      'scope': get('SCOPE', values.get('CLOUDFLARE_SCOPE', 'account')),
                      'host_since': since, 'caddy': csv(get('CADDY_LOGS')),
                      'extras': csv(get('EXTRA_FEEDS')),
                      'api_paths': csv(get('API_PATHS', '/api,/graphql')),
                      'mcp_paths': csv(get('MCP_PATHS', '/mcp'))})
    if not sites or len({s['id'] for s in sites}) != len(sites) or len({s['path'] for s in sites}) != len(sites):
        raise ValueError('Configure at least one site with unique IDs and report paths')
    if not any(not site['path'] for site in sites):
        raise ValueError('One site must use an empty SITE_REPORT_PATH for the dashboard root')
    data = Path(values.get('GOACCESS_DATA_DIR', './data')).expanduser().resolve()
    return values, sites, data
