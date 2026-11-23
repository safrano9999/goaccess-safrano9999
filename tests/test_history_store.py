import gzip
import ipaddress
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from goaccess_custom.history_store import database, ingest
from history import prepare_inputs


class HistoryStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / 'access.json'
        self.db = database(self.root / 'events.sqlite')
        self.addCleanup(self.db.close)

    def line(self, ts, **kw):
        row = dict(ts=ts, request=dict(remote_ip='192.0.2.1', method='GET', uri='/hello'), status=200)
        row.update(kw)
        return json.dumps(row).encode() + b'\n'

    def count(self):
        return self.db.execute('SELECT count(*) FROM events').fetchone()[0]

    def test_rotation_partial_line_and_late_event(self):
        first, second, late = [self.line(ts) for ts in (3, 4, 2)]
        self.log.write_bytes(first + second[:-1])
        ingest(self.db, self.log, 10)
        self.assertEqual(self.count(), 1)
        self.log.write_bytes(first + second)
        ingest(self.db, self.log, 10)
        rotated = self.root / 'access-1.json.gz'
        rotated.write_bytes(gzip.compress(first + second))
        self.log.write_bytes(late)
        ingest(self.db, rotated, 10)
        ingest(self.db, self.log, 10)
        self.assertEqual(self.count(), 3)
        self.assertEqual(ingest(self.db, rotated, 10), 0)

    def test_bad_line_rolls_back_records_and_offset(self):
        self.log.write_bytes(self.line(1))
        ingest(self.db, self.log, 10)
        self.log.write_bytes(self.line(1) + self.line(2) + b'broken\n')
        with self.assertRaises(ValueError):
            ingest(self.db, self.log, 10)
        self.assertEqual(self.count(), 1)
        self.log.write_bytes(self.line(1) + self.line(2) + self.line(3))
        self.assertEqual(ingest(self.db, self.log, 10), 2)
        self.assertEqual(self.count(), 3)

    def test_acceptance_user_agent_only_appears_in_all_report_input(self):
        ua = 'F24Sales-deploy-verification/1.0'
        self.log.write_bytes(self.line(1, user_agent=ua) + self.line(2, user_agent='Browser/1.0'))
        ingest(self.db, self.log, 10)
        prepare_inputs(self.db, self.root, 0, {ua.casefold()})
        self.assertEqual(len((self.root / 'all.log').read_text().splitlines()), 2)
        humans = (self.root / 'humans.log').read_text().splitlines()
        self.assertEqual([json.loads(line)['ua'] for line in humans], ['Browser/1.0'])

    def test_worker_and_edge_stay_in_separate_layers(self):
        ray = '1122334455667788'
        self.log.write_bytes(self.line(1, request=dict(
            method='GET', uri='/hello?q=abc', remote_ip='192.0.2.1', headers={'Cf-Ray':[ray+'-ABC']})))
        ingest(self.db, self.log, 0, ipaddress.ip_network('192.0.2.0/24'))
        edge = self.root / 'cloudflare.json'
        edge.write_bytes(self.line(2, source='cloudflare', cloudflare={'RayID':'abcdabcdabcdabcd'}, event_id='edge-1'))
        ingest(self.db, edge, 0)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.db.execute('SELECT edge,included,path FROM events ORDER BY id').fetchall(),
                         [(0, 1, '/hello'), (1, 0, '/hello')])
