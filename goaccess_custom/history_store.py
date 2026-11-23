"""Private checkpointed journal of edge and origin observations for one site."""
from contextlib import closing
import gzip
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE, edge INTEGER NOT NULL, included INTEGER NOT NULL,
 ts REAL NOT NULL, path TEXT NOT NULL, status INTEGER NOT NULL, record TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS path_ts ON events(path, ts);
CREATE TABLE IF NOT EXISTS sources (
 path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, inode INTEGER,
 offset INTEGER, first TEXT, tail TEXT, rows INTEGER, oldest REAL, newest REAL
);

"""
UPSERT = """
INSERT INTO events(identity,edge,included,ts,path,status,record) VALUES (?,?,?,?,?,?,?)
ON CONFLICT(identity) DO NOTHING
"""


def database(path):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    return con


def digest(data):
    return hashlib.sha256(data).hexdigest()


def strip_query(text):
    return str(text or '').split('?', 1)[0].split('#', 1)[0]


def normalize(row, trusted, cutoff):
    q = row['request']
    headers = {k.lower(): v[0] for k, v in q.get('headers', {}).items()
               if isinstance(v, list) and v}
    edge = row.get('source') == 'cloudflare'
    cf = row.get('cloudflare', {})
    forwarded = not edge and trusted and ipaddress.ip_address(q['remote_ip']) in trusted
    ray = cf.get('RayID') if edge else headers.get('cf-ray') if forwarded else None
    ray = str(ray or '').lower().split('-', 1)[0]
    path = strip_query(q['uri']) or '/'
    method = q['method']
    # Multiple observations of a ray may concern different origin subrequests.
    if edge:
        key = ['edge', row['event_id']]
    elif re.fullmatch('[0-9a-f]{16,32}', ray):
        # Deduplicate copies, retaining distinct requests even if a ray is reused.
        key = ['origin', ray, row['ts'], method, path, q.get('remote_port')]
    else:
        # Unmodified fields common to raw and cutover copies (including direct traffic).
        key = ['origin', row['ts'], q['remote_ip'], q.get('remote_port'), method,
               q['uri'], row.get('duration'), row.get('size'), row['status']]
    ip = (headers.get('cf-connecting-ip') if forwarded else None) or q.get('client_ip') or q['remote_ip']
    host = (headers.get('x-forwarded-host') if forwarded else None) or q.get('host') or '-'
    record = dict(ip=ip, host=host, proto=q.get('proto') or '-', method=method,
                  ua=row.get('user_agent') or headers.get('user-agent') or '-',
                  ref=strip_query(row.get('referer') or headers.get('referer')) or '-',
                  size=row.get('size', 0), duration=row.get('duration', 0),
                  asn=cf.get('ClientASN'), cache=cf.get('CacheCacheStatus'))
    ts = float(row['ts'])
    # This site switched measurement layers at the frozen edge watermark.
    # Worker subrequests generally have new rays, so cross-layer ray joins
    # would count the same public request twice. Direct Caddy visits still count.
    included = ts <= cutoff if edge else not (forwarded and ray and ts <= cutoff)
    return (digest(json.dumps(key, separators=(',', ':')).encode()), int(edge), int(included),
            float(row['ts']), path, int(row['status']), json.dumps(record, separators=(',', ':')))


def tail_digest(stream, offset):
    start = max(0, offset - 256)
    stream.seek(start)
    return digest(stream.read(offset - start))


def ingest(con, path, cutoff, trusted=None):
    """Commit complete records and their uncompressed offset in the same transaction."""
    path = Path(path)
    prev = con.execute('SELECT size,mtime,inode,offset,first,tail,rows,oldest,newest FROM sources WHERE path=?',
                       (str(path),)).fetchone()
    with path.open('rb') as raw:
        st = os.fstat(raw.fileno())
        signature = (st.st_size, st.st_mtime_ns, st.st_ino)
        if prev and prev[:3] == signature:
            return 0
        compressed = path.suffix == '.gz'
        with closing(gzip.GzipFile(fileobj=raw) if compressed else raw) as stream:
            first = stream.readline()
            if not first.endswith(b'\n'):
                return 0
            fingerprint = digest(first)
            offset = 0
            if prev and prev[4] == fingerprint and (compressed or prev[3] <= st.st_size):
                if tail_digest(stream, prev[3]) == prev[5]:
                    offset = prev[3]
            stream.seek(offset)
            count = 0
            rows, oldest, newest = prev[6:] if offset else (0, None, None)
            with con:
                while compressed or stream.tell() < st.st_size:
                    line = stream.readline()
                    if not line.endswith(b'\n'):
                        break
                    try:
                        values = normalize(json.loads(line), trusted, cutoff)
                        con.execute(UPSERT, values)
                        ts = values[3]
                        oldest = min(oldest, ts) if oldest is not None else ts
                        newest = max(newest, ts) if newest is not None else ts
                    except (ValueError, TypeError, KeyError, IndexError):
                        raise ValueError(f'Invalid record in {path.name} at byte {offset}') from None
                    offset += len(line)
                    count += 1
                con.execute('INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (str(path), *signature, offset, fingerprint, tail_digest(stream, offset),
                             rows + count, oldest, newest))
    return count
