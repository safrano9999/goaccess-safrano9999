from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from goaccess_custom.cloudflare import Journal, normalize
from goaccess_custom.config import load
from goaccess_custom.reports import records, request_kind, visitor
from goaccess_custom import reports

NOW = datetime(2026, 10, 23, 16, tzinfo=timezone.utc)


def event(ray='one', when=NOW-timedelta(hours=1), host='example.test'):
    return {'RayID': ray, 'EdgeStartTimestamp': when.isoformat(), 'EdgeEndTimestamp': (when+timedelta(milliseconds=10)).isoformat(),
            'ClientIP': '192.0.2.1', 'ClientRequestHost': host, 'ClientRequestSource': 'eyeball',
            'ClientRequestMethod': 'POST', 'ClientRequestPath': '/mcp?secret=hidden',
            'ClientRequestProtocol': 'HTTP/2', 'ClientRequestUserAgent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15 Safari/604.1',
            'ClientRequestReferer': 'https://example.test/?token=hidden', 'ClientCountry': 'AT',
            'EdgeResponseStatus': 200, 'EdgeResponseBodyBytes': 100}


def test_window_scope_and_private_fields():
    raw=event()
    result=normalize(raw,['example.test'],NOW-timedelta(hours=24),NOW)
    assert result['request']['uri']=='/mcp'
    assert result['referer']=='https://example.test/'
    assert 'secret' not in json.dumps(result)
    assert normalize(event(when=NOW-timedelta(hours=25)),['example.test'],NOW-timedelta(hours=24),NOW) is None
    assert normalize(event(host='other.test'),['example.test'],NOW-timedelta(hours=24),NOW) is None
    assert normalize({**raw,'ClientRequestSource':'origin'},['example.test'],NOW-timedelta(hours=24),NOW) is None


def test_overlapping_pulls_are_deduplicated_and_survive_log_copy(tmp_path):
    path=tmp_path/'logs/access-cloudflare.json'
    state=tmp_path/'state'
    journal=Journal(path,state)
    obj={'key':'a','etag':'1','last_modified':NOW.isoformat()}
    args=(['example.test'],NOW-timedelta(hours=24),NOW)
    assert journal.ingest([event()],obj,*args)['added']==1
    journal.close()
    # Same content, new inode: precisely what a home or named-volume copy does.
    replacement=path.with_suffix('.copied')
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    journal=Journal(path,state)
    assert journal.ingest([event(),event('two')],{**obj,'key':'b'},*args)=={'added':1,'duplicate':1,'outside_window_or_scope':0}
    journal.close()
    assert len(path.read_text().splitlines())==2


def test_corrupt_batch_does_not_leave_partial_events_or_receipts(tmp_path):
    journal=Journal(tmp_path/'logs.json',tmp_path/'state')
    obj={'key':'a','etag':'1','last_modified':NOW.isoformat()}
    with pytest.raises(ValueError):
        journal.ingest([event(),{**event('bad'),'ClientIP':'invalid'}],obj,['example.test'],NOW-timedelta(hours=24),NOW)
    assert not journal.seen_object(obj)
    assert journal.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]==0
    assert journal.log_path.read_bytes()==b''
    journal.close()


def test_incomplete_uncommitted_tail_is_recovered(tmp_path):
    path=tmp_path/'log.json'
    journal=Journal(path,tmp_path/'state')
    journal.close()
    with path.open('ab') as f: f.write(b'{"partial":')
    journal=Journal(path,tmp_path/'state')
    assert path.read_bytes()==b''
    journal.close()


def test_numbered_groups_and_caddy_only_site(tmp_path):
    values={'SITE_NAME':'First','SITE_ID':'first','SITE_REPORT_PATH':'',
            'SITE_NAME_02':'Second','SITE_ID_02':'second','SITE_REPORT_PATH_02':'second',
            'SITE_HOSTS_02':'a.test,b.test','SITE_PREFIX_02':'requests',
            'SITE_LOGPUSH_JOB_02':'second-job','CLOUDFLARE_BUCKET':'bucket',
            'GOACCESS_DATA_DIR':str(tmp_path)}
    _,sites,_=load(values)
    assert [s['id'] for s in sites]==['first','second']
    assert sites[1]['hosts']==['a.test','b.test']
    assert sites[0]['prefix']==''
    assert request_kind('/mcp',sites[0])=='mcp'
    assert request_kind('/api/calculate',sites[0])=='api'
    assert request_kind('/apiary',sites[0])=='web'
    with pytest.raises(ValueError): load({**values,'SITE_REPORT_PATH_02':'../outside'})


def test_caddy_and_cloudflare_history_are_combined_without_double_counting(tmp_path):
    site={'id':'first','caddy':[str(tmp_path/'legacy*.json')]}
    row=normalize(event(),['example.test'],NOW-timedelta(hours=24),NOW)
    log=tmp_path/'sites/first/logs/access-cloudflare.json'
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps(row)+'\n')
    # Old bind mount may still contain the migrated Cloudflare log. Ignore it.
    (tmp_path/'legacy-cloudflare.json').write_text(json.dumps(row)+'\n')
    caddy={**row,'source':'caddy','event_id':'caddy'}
    (tmp_path/'legacy.json').write_text(json.dumps(caddy)+'\n'+json.dumps(caddy)+'\n')
    assert len(list(records(site,tmp_path)))==2
    result=visitor(row,'mcp',None)
    assert result['country']=='AT' and 'Safari' in result['browser'] and 'iOS' in result['os']


def test_native_html_is_published_without_a_unicode_roundtrip(tmp_path, monkeypatch):
    raw=normalize(event(),['example.test'],NOW-timedelta(hours=24),NOW)
    log=tmp_path/'legacy.json'
    raw['source']='caddy'
    log.write_text(json.dumps(raw)+'\n')
    values,sites,data=load({'SITE_NAME':'Example','SITE_ID':'example',
                          'SITE_CADDY_LOGS':str(log),'GOACCESS_DATA_DIR':str(tmp_path/'data')})
    html=b'<!doctype html><html><head><link rel="icon" href="data:old"></head><body>Native report: \xc0</body></html>'
    def run(command, **kwargs):
        target=next(part.split('=',1)[1] for part in command if part.startswith('--output='))
        Path(target).write_bytes(html)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(reports.subprocess,'run',run)
    reports.render(values,sites,data)
    result=(data/'report/index.html').read_bytes()
    assert result==reports.add_favicon(html)
    assert b'Native report: \xc0' in result
    assert b'data:old' not in result
    assert result.count(b'href="/assets/goaccess.svg"')==1
