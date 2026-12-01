# Development and maintenance

For maintainers changing the code. Architecture, conventions, and design rationale are in
[`CLAUDE.md`](../CLAUDE.md); the services and their per-tier URLs are in [services.md](services.md).

## Repository structure

```
anvil_release_qc/
├── src/anvil_release_qc/        # the importable package (all logic)
│   ├── cli.py                #   CLI entrypoint: ade-qc, tdr-qc, azul-login, load-release-table
│   ├── config.py             #   tier resolution: flags > optional local YAML > built-in defaults
│   ├── auth.py, azul_auth.py #   Google ADC + Terra-user resolution (logged); Azul token capture
│   ├── safety.py             #   the fail-closed safety model (consent gate, signed-URL containment, …)
│   ├── pipeline.py           #   the wired export/import + QC flows
│   ├── release_table.py      #   release-tracking sheet → anvil<N>_qc data table + anvil<N>_qc_set batches
│   ├── clients/              #   HTTP clients: azul (+ redacting base); `toolkit.py` runs pyops-service-toolkit's TDR / TerraWorkspace / Terra (Sam) under the same token pinning + redaction; `firecloud.py` (import job), `rawls.py` (auth-domain helper)
│   └── compare/              #   comparison engine: sources, engine, report, qc, …
├── wdl/                      # Terra/WDL wrappers + deploy guide (README.md)
├── docs/                     # architecture, service registry, flows, comparison, risks
├── scripts/                  # version bump, image publish (manual fallback), git-secrets setup, HAR scrubbing
├── config/                   # config.example.yaml (optional local settings; copy to gitignored config.yaml)
├── .github/workflows/        # PR version check; build + push the image on merge to dev
├── Dockerfile                # code-only image for WDL runs
└── CLAUDE.md                 # architecture & design context (maintainers)
```

## Dev setup, tests, lint

```bash
pip install -r requirements-dev.txt && pip install --no-deps -e .
pytest                                  # unit tests (mocked HTTP, no network)
ruff check . && ruff format --check .   # lint + format
```

## Conventions

- **Before committing**, install the secret-scanning hooks: `./scripts/setup-git-secrets.sh` (blocks
  tokens, keys, and signed-URL signatures). Requires [git-secrets](https://github.com/awslabs/git-secrets).
- **Capturing/refreshing API flows** (when a service API changes): follow
  [capturing_http_traffic.md](capturing_http_traffic.md), and always scrub a capture with
  `python scripts/scrub_har.py <capture>.har`. Raw captures live under `tmp/` (gitignored), never committed.
- **Releasing**: if your PR changes shipped code (`src/`, `Dockerfile`, `requirements.txt`,
  `pyproject.toml`, `wdl/*.wdl`), run `scripts/bump-version.sh patch|minor|major` and commit the result;
  merging to `dev` builds and pushes the image automatically. See
  [wdl/README.md](../wdl/README.md#1-publish-the-image-to-google-artifact-registry-gar).
- **WDL changes**: validate with womtool (Terra's Cromwell); see
  [wdl/README.md](../wdl/README.md#5-validate-wdl-changes-locally).
