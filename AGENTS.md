# Repository conventions

- Keep `config.sh` hardlinked to `../SCRIPTS/safrano9999/config/config.sh` when that SOT exists. Change project settings in the example files and `setup.sh`.
- Workflow and Containerfile SOT: `../SCRIPTS/githubactions/goaccess-safrano9999/`. Synchronize with `python3 ../SCRIPTS/githubactions/sync.py goaccess-safrano9999`.
- The final image is based on the pinned official `allinurl/goaccess` image. Do not replace its base with a separate Alpine or Python runtime image.
- Build and run image smoke tests only on GitHub-hosted runners. Pull locally only through Smart1.
- Keep the repository and GHCR package private. Runtime image: `ghcr.io/safrano9999/goaccess-safrano9999:latest`, with additional immutable `YYYY.MM.N` tags.
- Use English in code, documentation and the interface. No domain names, site-specific paths or credentials in runtime code.
- Only the last 24 hours are fetched from Cloudflare. Retained local history is cumulative. Repeated pulls must not count the same event twice.
