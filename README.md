# GoAccess — safrano9999

GoAccess with one shared Cloudflare log puller, read-only Caddy history and a dashboard for each configured website. The same Python commands run in the container and on a host.

The final image keeps the official, pinned `allinurl/goaccess` base. GoAccess 1.12, Python 3.15.1 and the additional libraries are installed and tested by GitHub Actions. The Containerfile clones this repository at the exact build commit. Both this repository and its GHCR package are private.

## Configure

Run `./setup.sh`. The shared `config.sh` is hardlinked to its SOT under `../SCRIPTS/safrano9999/config/` when available. Configure Cloudflare once, then add sites with its existing **new / next / skip** workflow. Numbered groups use `SITE_NAME`, `SITE_NAME_02`, and so on.

Each site selects its domains, existing Logpush job and R2 prefix, Caddy file globs, report path and API/MCP paths. Empty Cloudflare fields support Caddy-only reporting. No website name or domain is hardcoded in the application.

The dashboard includes country flags, client IPs, browsers, operating systems, crawlers, methods, statuses and separate web/API/MCP totals. All native GoAccess panels remain available. The burger menu switches websites. A read-only MaxMind-compatible database provides country lookup for historical Caddy traffic; Cloudflare records use Cloudflare's country field.

## Run

```sh
# Host: install GoAccess and the Python libraries globally using your host's policy.
python3 -m pip install -r requirements.txt
python3 goaccess.py serve
python3 goaccess.py pull

# Existing container: credentials come from its injected .env.
podman exec litellm-free-goaccess goaccess-pull
```

`serve` exposes only the generated report directory, at the configured address and port. Put the existing HTTPS reverse proxy in front of it. `pull` downloads only objects from the last **24 hours**, filters events to the same window and removes duplicate events across overlapping runs. Pulls are triggered externally; there is no in-container pull timer.

Logs, deduplication state and generated reports belong in one named volume at `/data`. Mount historical Caddy logs and optional GeoIP files read-only. Copy existing Cloudflare journals and their state into each site's data directory before switching the container. The JSON log is authoritative; its derived index recovers after a filesystem or volume copy.

The host Oneshot in `deploy/` invokes the running container using `podman exec`; it can be triggered by the existing post-scan chain. Configuration examples are provided for the shared setup flow. Image references use `ghcr.io/safrano9999/goaccess-safrano9999:latest`; successful builds also receive an immutable `YYYY.MM.N` tag. Pull exclusively through Smart1.

## Full-history reports on ucore

The dashboard root and `/report-all.html` show the full primary history.
`/report-humans.html` excludes GoAccess crawlers, the listed AI agents, all
404 responses, configured owner addresses, and recognized monitoring agents
and health paths. The WebUI acceptance agent `F24Sales-deploy-verification/1.0`
appears only in the all-traffic report. These are filtered requests and daily GoAccess unique
visitors. They do not establish a person's identity. The existing site switcher
and recent-visitor dashboard are available at `/index.html`.

The host timer invokes `history.py deploy/ucore-history.toml` every quarter
hour. It uses the existing GoAccess executable in the running container.
The named data volume holds the private SQLite ledger, Oracle mirror, and
separate GoAccess databases for the two reports. A source checkpoint and its
complete records commit together. Gzip and renamed files are deduplicated using
event identities. A staged generation restores the previous databases, parses
the newly committed events, persists both databases, and switches a single
pointer after both reports and their high-water mark are durable. Changed
filter or geolocation configuration causes a rebuild from the ledger. Back up
the named volume, including the private history directory.

The Oracle cutover receipt supplies the last timestamp measured at the
Cloudflare edge. The primary timeline counts the site's edge journal through
that timestamp, then its Caddy origin requests. Direct Caddy observations are
retained across the cutover. The Worker usually assigns a new Ray ID on its
origin leg. The all-traffic report therefore displays post-cutover edge
observations separately, with their time coverage, response statuses, cache
outcomes and target hits. Its expandable source table includes the UTC limits
and line counts for each physical input, including mirrored copies.

On ucore the GeoIP directory is `~/safrano9999/goaccess-safrano9999/geoip/`.
The generated Compose and Quadlet configurations mount it read-only at
`/geoip`. Install the licensed `GeoLite2-City.mmdb` and `GeoLite2-ASN.mmdb`
files there, readable by the service account. The next quarter-hour run
detects the editions and rebuilds both reports from the private ledger.
The fallback is `geoip/dbip-country-lite.mmdb`. Its source, license,
attribution and SHA-256 are in `geoip/SOURCE.json`. Back up the local MMDB
files separately from Git. To recover DB-IP Country on a fresh host, restore
the file into this directory and verify its checksum against that receipt.

The host-side recent visitors service reads the same country file. Install
`deploy/litellm-free-recent-visitors.service.d/40-goaccess-geoip.conf` under
the matching user systemd drop-in directory and run `systemctl --user
daemon-reload`. Cloudflare's observed ClientASN is available for its own records.
Referrer queries removed by upstream logging cannot supply search keyphrases.

After a deployment, use the actual UTC completion timestamp. From this
repository, the following commands run the regular job immediately, check its
result and count responses after the deployment for an exact query-free path.
The last command can be repeated with `--layer edge` for the separate
Cloudflare measurement and with additional `--path` arguments.

```sh
systemctl --user start goaccess-history.service
systemctl --user show goaccess-history.service -p Result -p ExecMainStatus
systemctl --user list-timers goaccess-history.timer
python3 history.py deploy/ucore-history.toml --since "$DEPLOYED_AT_UTC" \
  --host www.f24-sales.com --path /static/plattform/canonical.js
```

The result includes publication and event times. A target with zero hits had
no observed requests in that window. On a new host, install the two user units
from `deploy/` and the Quadlet drop-in under the matching container's
`.container.d` directory. Reload the user manager, activate the GoAccess
service with the drop-in, then enable `goaccess-history.timer` with `--now`.
