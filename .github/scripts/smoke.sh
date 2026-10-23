#!/usr/bin/env bash
# Source of truth: SCRIPTS/githubactions. Generated copies are overwritten.
set -euo pipefail
fixture="$RUNNER_TEMP/goaccess-fixture"
mkdir -p "$fixture/logs" "$fixture/data"
python3 - "$fixture" <<'PY'
import json,sys,time
from pathlib import Path
root=Path(sys.argv[1])
rows=[]
for index,path in enumerate(('/', '/mcp', '/api/calculate', '/graphql')):
 rows.append({'ts':time.time()-index,'request':{'client_ip':'192.0.2.1','method':'GET','proto':'HTTP/2','host':'example.test','uri':path},
              'status':200,'size':100,'duration':0.01,'user_agent':'Mozilla/5.0 Firefox/131.0','referer':'-'})
(root/'logs/access.json').write_text(''.join(json.dumps(row)+'\n' for row in rows))
PY
docker run -d --name goaccess-smoke -p 127.0.0.1:18080:8080 \
  -v "$fixture/logs:/legacy:ro" -v "$fixture/data:/data" \
  -e SITE_NAME=Example -e SITE_ID=example -e SITE_CADDY_LOGS=/legacy/access.json \
  -e SITE_NAME_02=Other -e SITE_ID_02=other -e SITE_REPORT_PATH_02=other \
  "$IMAGE_REF"
trap 'docker logs goaccess-smoke; docker rm -f goaccess-smoke' EXIT
for attempt in {1..30}; do
  if curl --fail --silent http://127.0.0.1:18080/summary.json -o "$fixture/summary.json"; then break; fi
  sleep 1
done
python3 - "$fixture/summary.json" <<'PY'
import json,sys
d=json.load(open(sys.argv[1]))
assert d['total']=={'web':1,'mcp':1,'api':2},d
assert len(d['visitors'])==4
assert d['country_flags'] is True
assert 'Firefox' in d['visitors'][0]['browser']
PY
curl --fail --silent http://127.0.0.1:18080/ -o "$fixture/index.html"
grep -q '/assets/dashboard.js' "$fixture/index.html"
curl --fail --silent http://127.0.0.1:18080/other/ > /dev/null
curl --fail --silent http://127.0.0.1:18080/sites.json > /dev/null
curl --fail --silent http://127.0.0.1:18080/assets/dashboard.js > /dev/null
docker exec goaccess-smoke goaccess-pull > "$fixture/pull.json"
python3 - "$fixture/pull.json" <<'PY'
import json,sys
assert json.load(open(sys.argv[1]))['status']=='ok'
PY
docker exec goaccess-smoke python3 -c 'import sys; assert sys.version_info[:3] == (3,15,1)'
