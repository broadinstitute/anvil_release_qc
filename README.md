# anvil-release-qc

**Automated quality control for AnVIL data releases.**

> **Status:** validated end-to-end against **production** for **open-access and controlled-access**
> datasets. Controlled-access is **security-team approved** (all AnVIL data) and enabled by an explicit,
> default-off opt-in — see [Security model](#security-model).

## Table of contents

- [Overview](#overview)
- [Purpose](#purpose)
- [What it does](#what-it-does)
- [Who this is for — start here](#who-this-is-for--start-here)
- [Using it (quickstart)](#using-it-quickstart)
- [What it checks — and what it doesn't](#what-it-checks--and-what-it-doesnt)
- [Security model](#security-model)
- [Running in Terra (Docker + WDL)](#running-in-terra-docker--wdl)
- [Repository structure](#repository-structure)
- [For maintainers / development](#for-maintainers--development)
- [Documentation](#documentation)
- [Status & license](#status--license)

## Overview

AnVIL hosts hundreds of biomedical datasets, each combining relational tabular data with cloud file
blobs. Every dataset is released to researchers through a four-system pipeline:

```
ADSW  ──ingestion──▶  TDR  ──indexing──▶  ADE  ──PFB export──▶  AW
```

- **ADSW** — AnVIL Data Submittal Workspace: the Terra workspace where a submitter's tabular + file data lands.
- **TDR** — Terra Data Repository: the dataset is ingested here and exposed as a **snapshot** — the **source of truth** for QC.
- **ADE** — AnVIL Data Explorer: indexes the dataset and exports it as **PFB**.
- **AW** — Analysis Workspace: a researcher's Terra workspace that receives the export.

`anvil-release-qc` verifies each hop of this pipeline automatically, so a release can be trusted
end-to-end.

## Purpose

With hundreds of datasets, release verification done by hand doesn't scale — and the stakes are high:
data can be **silently lost** between systems, and **controlled-access metadata must stay protected**.
This tool replaces the manual checks with **thorough, API-driven automation** that:

- treats the **TDR snapshot as the source of truth** and compares each downstream copy against it,
- runs **fail-closed** — proceeding only when it can prove a dataset is open-access (see [Security model](#security-model)),
- produces a clear PASS/FAIL report on every run, suitable for batch use across many datasets.

## What it does

The operations, one per concern (two routes for the release export):

| Command | Verifies | Pipeline hop | Typically run by |
|---|---|---|---|
| **`ade-qc`** | a snapshot exports/imports into a new Analysis Workspace via the **ADE/Azul** export, then that workspace matches the snapshot (tables, rows, columns, auth domain) | TDR → ADE → AW | Operations / data QA |
| **`tdr-qc`** | the same end result via a **direct TDR export** (no ADE/Azul) — for very large datasets that fail ADE export | TDR → AW | Operations / data QA |

All runs are **open-access only** by default — a fail-closed safety gate blocks anything else (see
[Security model](#security-model)).

## Who this is for — start here

| If you are… | Start with |
|---|---|
| **Operations** (running ingestion / releases) | [Using it](#using-it-quickstart) · [Running in Terra](#running-in-terra-docker--wdl) |
| **Data curation / QA** | [What it checks — and what it doesn't](#what-it-checks--and-what-it-doesnt) |
| **Security** | [Security model](#security-model) |
| **Just want to try it** | [Using it (quickstart)](#using-it-quickstart) |

## Using it (quickstart)

### Prerequisites

- **Python 3.13** (the repo pins 3.13.x via `.python-version`).
- The **`gcloud` CLI** for credentials.
- Access to the AnVIL/Terra **tier** you'll run against (dev or prod), with a Google account authorized
  for TDR, BigQuery, and Terra.

### Setup

```bash
# 1. Clone, create a virtualenv, install
git clone https://github.com/broadinstitute/anvil_release_qc.git
cd anvil_release_qc
python -m venv .venv && source .venv/bin/activate
pip install -e .

# 2. Sign in to Google (serves TDR, BigQuery, Terra) with your Terra account.
gcloud auth application-default login
```

That is enough for **prod**: billing defaults to `--billing-project anvil-developer-work` and
`--billing-google-project-id terra-ec38e08d` (override either with the flag). For **dev**, pass both flags
(there are no dev defaults). An **optional** gitignored `config/config.yaml` (copy
`config/config.example.yaml`) saves per-tier local settings — a saved ADC file per tier, your Azul token
file, the batch runner's `qc_workspace_name`, or billing overrides — and is loaded automatically when
present (or via `--config <path>`). The WDLs never use it.

Open-access datasets need nothing more. Controlled-access is enabled with the default-off
`--allow-controlled-access` opt-in (security-team approved): `ade-qc` additionally needs an Azul token
(`anvil-release-qc azul-login --tier <tier>`), while `tdr-qc` needs none — your own Terra account must
already grant access to the controlled data.

> **New operator?** See [`docs/operator_onboarding.md`](docs/operator_onboarding.md) for the full
> credentials + access setup (and `--verify-auth` to confirm it before your first run).

### The common commands

**Full release QC (ADE/Azul export) — export a snapshot to a new workspace and verify it:**

```bash
anvil-release-qc ade-qc --snapshot-id <tdr-snapshot-id> --tier prod --catalog anvil15
#   add --dry-run to validate the export side only (no workspace created, no import run)
```

**Same QC via a direct TDR export** (no ADE/Azul; for very large datasets that fail ADE export):

```bash
anvil-release-qc tdr-qc --snapshot-id <tdr-snapshot-id> --tier prod
#   uses Terra credentials throughout — no Azul token; add --dry-run for the export side only
#   controlled-access: add --allow-controlled-access (no token; your Terra account must have access)
```

**Verify your auth first** — a fast, side-effect-free preflight (identity + snapshot access + consent;
no export, no signed URL). Handy when switching between accounts/tiers/data programs:

```bash
anvil-release-qc tdr-qc --snapshot-id <tdr-snapshot-id> --tier prod --verify-auth   # also on ade-qc
#   prints "✓ AUTH VERIFIED — … operating as <you>; snapshot <name> readable and <open|controlled> …"
```

Every command exits **`0` on PASS** and **non-zero on failure**, so it gates cleanly in scripts and
workflows.

### Loading a release's data table

`load-release-table` reads the release-tracking Google Sheet (tab `AnVIL Prod`) and upserts every
snapshot marked `1` in `anvil<N>` into table `anvil<N>_qc` (default workspace
`anvil-developer-work/anvil_release_qc`), then groups them into table `anvil<N>_qc_set` in sets of at most
150 snapshots (`--set-batch-size <n>` to change), for launching the QC a batch at a time. It runs **locally only**: there is no WDL, because the Terra
workspace's VPC Service Controls perimeter blocks the Google Sheets API from workflow VMs.

**One-time access setup.** The sheet is read as the ops Sheets service account
`google-sheets-sa@ops-team-metrics.iam.gserviceaccount.com`, whose key is in the Secret Manager secret
**`sheets_sa`** in the Google project **`ops-team-metrics`**. Each person who runs the command needs:

1. **Secret Manager Secret Accessor** on that secret for their own **Broad account** (a local run uses
   your regular account, not a Terra proxy group). Basic Viewer/Editor/Owner roles are **not** enough:
   they can't read a secret's value. An `ops-team-metrics` admin grants it:
   ```bash
   gcloud secrets add-iam-policy-binding sheets_sa --project ops-team-metrics --member="user:<their-email>@broadinstitute.org" --role="roles/secretmanager.secretAccessor"
   ```
   (or in the Cloud Console: Security → Secret Manager → `sheets_sa` → Permissions → Grant access).
2. **Writer** (or owner) access to the target Terra workspace, to write its data tables.

The sheet itself is already shared with the service account.

**Set up and run** (Python 3.13 via pyenv + pyenv-virtualenv; `brew upgrade pyenv` if
`pyenv install` doesn't know 3.13.14):

```bash
pyenv install 3.13.14
pyenv virtualenv 3.13.14 validate-anvil-release
cd anvil_release_qc && pyenv activate validate-anvil-release
pip install -r requirements.txt && pip install --no-deps -e .
gcloud auth application-default login            # your Broad account; no extra scopes needed

anvil-release-qc load-release-table --release 16 --dry-run   # read the sheet, log the row count only
anvil-release-qc load-release-table --release 16             # upload anvil16_qc + anvil16_qc_set
anvil-release-qc load-release-table --release 16 --set-batch-size 100   # sets of 100 instead of 150
```

Use `pyenv activate`, not `pyenv local` (which would rewrite the committed `.python-version`). Logs go to
the console at INFO (`INFO: <time> : <message>`), with the number of snapshots found and the upload
result. Options, what it loads, and when it fails: **[`docs/release_table.md`](docs/release_table.md)**.

### Batch execution across many datasets

A release can carry **hundreds** of datasets. The separate **`qc-batch-runner`** CLI (a "meta-pipeline")
runs one QC pipeline over a list of snapshots, holding only a few workflows in flight at once — so the
shared workspace stays responsive — and records each verdict in the data table as usual:

```bash
qc-batch-runner -p ade_qc --table anvil15_qc -s snapshots.tsv --tier prod --dry-run    # plan only
qc-batch-runner -p ade_qc --table anvil15_qc -s snapshots.tsv --tier prod              # run (cap 5)
#   -s: a TSV with a 'snapshot_id' column (e.g. exported from the shared QC workspace's data table)
```

→ Full detail — inputs, the concurrency + Azul-token pacing, outcome classification, and limitations:
**[`docs/qc_batch_runner.md`](docs/qc_batch_runner.md)**.

### Reading the report

```
Table comparison — PASS (13 tables compared, 0 failing)
  reference (TDR): TDR snapshot BigQuery datarepo-xxxxxxxx.ANVIL_<dataset>_<snapshot>
  candidate (AW):  AW anvil-developer-work/ops-validation-qc_anvil_ade_<snapshot>_<YYYYMMDDHHMM>
    OK  anvil_activity             rows     1417 -> 1417     cols(ne)    6 -> 8     OK
    OK  anvil_biosample            rows      589 -> 589      cols(ne)    9 -> 11    OK
    ...
  excluded — empty TDR tables (expected drop): ['anvil_alignmentactivity', ...]
  excluded — TDR system tables (TDR-only internals): ['datarepo_row_ids']

Auth-domain check — PASS
  snapshot (expected): ['AUTH_<...>']
  workspace (actual):  ['AUTH_<...>']

Overall QC — PASS
```

- the first line is the headline **PASS / FAIL**; each table is marked **`OK`** or **`XX`**,
- **`rows A -> B`** compares the reference (TDR, left) to the candidate (AW, right); **`cols(ne)`** compares
  TDR's non-empty column count to the AW's (Terra may add columns, never drop them),
- **"excluded" / "SKIPPED"** lines list tables intentionally not compared, with the
  reason — `SKIPPED` covers `file_inventory` (never imported) and any table over **350,000 rows** (too
  large for Terra to import); skipped tables never fail the QC. See
  [What it checks](#what-it-checks--and-what-it-doesnt).

## What it checks — and what it doesn't

The comparison is organized into **four tiers of increasing depth**:

- **T1 — Table parity** *(now)* — every expected table is present (1:1).
- **T2 — Row & column counts** *(now)* — row counts match per table, and no column is dropped.
- **T3 — Row identity** *(deferred)* — the *same* rows are present (id-set parity).
- **T4 — Cell values** *(deferred)* — cell-by-cell value comparison.

The release flow additionally verifies the **authorization domain**. Expected differences are
normalized away so they don't cause false failures: empty source tables/columns Terra drops on import,
TDR system tables (`datarepo_row_ids`), and import-added tables (the DUOS registration record). Tables
the import does not carry are **skipped** and noted in the report rather than failed: `file_inventory`,
and any table with more than **350,000 rows**.

Because today's checks are **count-level (T1–T2)**, equal counts do not prove the *same* rows or values
are present — so for high-stakes datasets, **human review still matters**.

→ Full detail, the normalizations, and the **"Limitations & where human review matters most"** list:
**[`docs/comparison.md`](docs/comparison.md)**.

## Security model

A controlled-access PFB **signed URL** grants direct access to an NIH study's controlled data;
mishandling one is a Federal Data Management Incident (DMI). The tool is built **fail-closed** around
that risk:

1. **Consent gate** — by default the pipeline proceeds only when the snapshot's `consentCode` is exactly
   **`NRES`** (open-access); anything else, including empty or unknown, is blocked **before any signed URL
   is generated**. Controlled-access requires the explicit opt-in below.
2. **Signed-URL containment** — the PFB signed URL is a guarded value with a single reveal point (the
   import hand-off); it cannot be logged or printed.
3. **Same-tier hand-off verification** — the signed URL is only ever delivered to the expected,
   same-tier import service and storage bucket.
4. **Bearer-token host-pinning** — each service token is only ever sent to its own HTTPS host.

**Controlled-access** was reviewed and **approved by the Broad security team** (no restrictions — all
AnVIL data). It's enabled by an **explicit, default-off opt-in** — `--allow-controlled-access` (CLI) /
`allow_controlled_access` (`anvil_data_explorer_qc.wdl`) — so the default stays fail-closed (open-access only) and every
controlled-access run is a deliberate, audit-logged choice; layers 2–4 apply regardless. Controlled
runs also need an Azul token, uploaded by `anvil-release-qc azul-login` to
`gs://<azul_token_bucket>/azul_token/<username>.txt` and read from there by each run — see
[`wdl/README.md`](wdl/README.md).

→ See [`src/anvil_release_qc/safety.py`](src/anvil_release_qc/safety.py) and risk **R8** in
[`docs/risk_register.md`](docs/risk_register.md).

## Running in Terra (Docker + WDL)

The same code runs non-interactively in Terra as a **code-only Docker image** driven by two **WDL**
workflows (`ade-qc`, `tdr-qc`). Credentials come from the workspace's runtime service
account (no config file; billing values are optional inputs with prod defaults); each run emits an
**`ade_qc_passed`** / **`tdr_qc_passed`** output you can sort/filter to triage failures across many
datasets at once. Per-stage **durations** and snapshot **data-volume counts** (tables / rows / values)
are in each run's report, even on a failed/timed-out run, to help characterize Terra Data Table capacity.

→ Build → push → run, and the full runtime model: **[`wdl/README.md`](wdl/README.md)**.

## Repository structure

```
anvil_release_qc/
├── src/anvil_release_qc/        # the importable package (all logic)
│   ├── cli.py                #   CLI entrypoint: ade-qc, tdr-qc, azul-login
│   ├── config.py             #   YAML + pydantic config; tier resolution
│   ├── auth.py, azul_auth.py #   Google ADC + Terra-user resolution (logged); Azul token capture
│   ├── safety.py             #   the fail-closed safety model (consent gate, signed-URL containment, …)
│   ├── pipeline.py           #   the wired export/import + QC flow
│   ├── clients/              #   HTTP clients: azul (+ redacting base); `toolkit.py` runs pyops-service-toolkit's TDR / TerraWorkspace / Terra (Sam) under the same token pinning + redaction; `firecloud.py` (import job), `rawls.py` (auth-domain helper)
│   └── compare/              #   comparison engine: sources, engine, report, qc, …
├── wdl/                      # Terra/WDL wrappers + deploy guide (README.md)
├── docs/                     # architecture, service registry, flows, comparison, risks
├── scripts/                  # version bump, image publish (manual fallback), git-secrets setup, HAR scrubbing
├── config/                   # config.example.yaml (optional local settings; copy to gitignored config.yaml)
├── .github/workflows/        # PR version check; build + push the image on merge to dev
├── Dockerfile                # code-only image for batch / WDL runs
└── CLAUDE.md                 # architecture & design context (maintainers)
```

## For maintainers / development

```bash
pip install -e '.[dev]'                 # dev deps: pytest, ruff, pip-tools
pytest                                  # unit tests (mocked HTTP, no network)
ruff check . && ruff format --check .   # lint + format
```

- **Before committing**, install the secret-scanning hooks: `./scripts/setup-git-secrets.sh` (blocks
  tokens, keys, and signed-URL signatures). Requires [git-secrets](https://github.com/awslabs/git-secrets).
- **Capturing/refreshing API flows** (when a service API changes): follow
  [`docs/capturing_http_traffic.md`](docs/capturing_http_traffic.md), and always scrub a capture —
  `python scripts/scrub_har.py <capture>.har`. Raw captures live under `tmp/` (gitignored), never committed.
- **Releasing**: if your PR changes shipped code (`src/`, `Dockerfile`, `requirements.txt`,
  `pyproject.toml`, `wdl/*.wdl`), run `scripts/bump-version.sh patch|minor|major` and commit the result;
  merging to `dev` builds and pushes the image automatically. See
  [`wdl/README.md`](wdl/README.md#1-publish-the-image-to-google-artifact-registry-gar).
- **WDL changes**: validate with womtool (Terra's Cromwell) — see
  [`wdl/README.md`](wdl/README.md#5-validate-wdl-changes-locally).
- Architecture, conventions, and design rationale: [`CLAUDE.md`](CLAUDE.md).

## Documentation

- [`docs/operator_onboarding.md`](docs/operator_onboarding.md) — **new operator? start here** — credentials, the two kinds of access, and verifying your setup.
- [`CLAUDE.md`](CLAUDE.md) — architecture, design decisions, conventions.
- [`docs/services.md`](docs/services.md) — service registry (repos, OpenAPI specs, per-tier URLs).
- [`docs/export_import_flow.md`](docs/export_import_flow.md) — the resolved ADE→Terra export/import API flow.
- [`docs/tdr_export_flow.md`](docs/tdr_export_flow.md) — the resolved TDR-direct→Terra export/import API flow (`tdr-qc`).
- [`docs/release_table.md`](docs/release_table.md) — `load-release-table`: build a release's `anvil<N>_qc` table (and its `anvil<N>_qc_set` batches) from the tracking sheet.
- [`docs/qc_batch_runner.md`](docs/qc_batch_runner.md) — `qc-batch-runner`: batch execution of a QC pipeline over many snapshots.
- [`docs/comparison.md`](docs/comparison.md) — what the comparisons check, and their limits.
- [`docs/risk_register.md`](docs/risk_register.md) — tracked project risks (incl. R8, the DMI risk).
- [`docs/capturing_http_traffic.md`](docs/capturing_http_traffic.md) — capturing & scrubbing HAR flows.
- [`wdl/README.md`](wdl/README.md) — Docker + WDL deployment.

## Status & license

Validated end-to-end against **production** for **open-access and controlled-access** datasets — the
`TDR → ADE → AW` release export (and the direct `TDR → AW` export) is under automated QC. Controlled-access is security-team approved and
enabled by a default-off opt-in (see [Security model](#security-model)). Licensed under [`LICENSE`](LICENSE).
