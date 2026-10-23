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
