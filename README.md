# anvil-release-qc

Automated quality control for AnVIL data releases. For each TDR snapshot in a release, it exports the
snapshot into a new Terra workspace and checks that workspace against the snapshot: the same tables,
row counts and columns, and the same authorization domain.

This page covers only how to run a release's QC. Background, what is checked, and the security model
are in [docs/overview.md](docs/overview.md); all other docs are listed [at the end](#more-documentation).

A release's QC takes three steps, all against the Terra workspace
**`anvil-developer-work/anvil_release_qc`**:

1. [Load the release's data table](#1-load-the-releases-data-table) from the release-tracking sheet (local).
2. [Upload your Azul token](#2-upload-your-azul-token) (local).
3. [Run the QC workflows in Terra](#3-run-the-qc-workflows-in-terra) on that table.

## Before you start: access

You need, on your Broad account:

- **Writer** (or Owner) on the Terra workspace `anvil-developer-work/anvil_release_qc`, with permission to
  run workflows. Each QC run creates its own workspace under the **`anvil-developer-work`** billing
  project, so you need to be a user of that billing project too, and the runs' BigQuery jobs are
  billed to Google project `terra-ec38e08d`, so you need BigQuery job access there.
- **Secret Manager Secret Accessor** on the secret `sheets_sa` in Google project `ops-team-metrics`. The
  release sheet is read as the ops Sheets service account, whose key is in that secret. Basic
  Viewer/Editor/Owner roles are not enough: they can't read a secret's value. An `ops-team-metrics` admin
  grants it:
  ```bash
  gcloud secrets add-iam-policy-binding sheets_sa --project ops-team-metrics --member="user:<their-email>@broadinstitute.org" --role="roles/secretmanager.secretAccessor"
  ```
  (or in the Cloud Console: Security → Secret Manager → `sheets_sa` → Permissions → Grant access).
- **Write access** to the Azul token bucket `gs://fc-secure-886bea29-8c4e-4568-920a-a8cfee18e659`.
- For **controlled-access** datasets, the NIH/dbGaP access to that data. The tool keeps no list of
  allowed users: what you can read is decided by your own Terra, TDR and Azul permissions.

More on credentials and access: [docs/operator_onboarding.md](docs/operator_onboarding.md).

## Local setup

Python 3.13 via pyenv + pyenv-virtualenv (`brew upgrade pyenv` if `pyenv install` doesn't know 3.13.14):

```bash
git clone https://github.com/broadinstitute/anvil_release_qc.git
cd anvil_release_qc
pyenv install 3.13.14
pyenv virtualenv 3.13.14 validate-anvil-release
pyenv activate validate-anvil-release
pip install -r requirements.txt && pip install --no-deps -e .
gcloud auth application-default login            # your Broad account; no extra scopes needed
```

Use `pyenv activate`, not `pyenv local` (which would rewrite the committed `.python-version`). After a
`git pull`, rerun the two `pip install` commands.

## 1. Load the release's data table

`load-release-table` reads the release-tracking Google Sheet (tab `AnVIL Prod`) and writes every snapshot
marked `1` in the release's `anvil<N>` column into table **`anvil<N>_qc`** of
`anvil-developer-work/anvil_release_qc`. It also writes table **`anvil<N>_qc_set`**, which groups those
snapshots into sets of at most 150 (`--set-batch-size <n>` to change), so you can launch the QC one set
at a time.

```bash
anvil-release-qc load-release-table --release 16 --dry-run   # read the sheet and log the counts; upload nothing
anvil-release-qc load-release-table --release 16             # write anvil16_qc and anvil16_qc_set
```

It only adds and updates rows, never deletes them, and fails without uploading anything if the sheet has
a problem (no `anvil<N>` column, a selected row without a Snapshot UUID, a duplicate UUID). It runs only
locally: Terra's network perimeter blocks the Sheets API from workflow VMs. Details:
[docs/release_table.md](docs/release_table.md).

## 2. Upload your Azul token

The ADE workflow (`ade-qc`) calls Azul, which needs its own token (it rejects your normal Google
credentials). Do this right before you launch `ade-qc` runs; `tdr-qc` doesn't need it.

**Get the token** from the Azul Swagger UI:

1. Go to <https://service.explore.anvilproject.org/swagger/index.html>.
2. Click **Authorize** and sign in with your Broad account.
3. Expand the first `GET` method, click **Try it out**, then **Execute**.
4. In the **Curl** box, copy your token: the long value after `Authorization: Bearer` (without the
   closing quote).

**Upload it** to `gs://fc-secure-886bea29-8c4e-4568-920a-a8cfee18e659/azul_token/<username>.txt`, where
`<username>` is your email before the `@` (e.g. `jdoe` for `jdoe@broadinstitute.org`). With the token
still on your clipboard (macOS):

```bash
pbpaste | gcloud storage cp - gs://fc-secure-886bea29-8c4e-4568-920a-a8cfee18e659/azul_token/<username>.txt
```

Piping the clipboard keeps the token out of your shell history and off your disk. The file should hold
just the token. Every `ade-qc` workflow you submit reads your token from there; you never paste it into
Terra.

The token lasts about **1 hour**. Each run uses it only in its first few minutes and refuses to start
with less than 10 minutes left, so launch your `ade-qc` runs soon after uploading it. Without a token,
`ade-qc` runs only on open-access datasets; with an expired one it stops with exit code 2. To refresh it,
repeat both steps.

## 3. Run the QC workflows in Terra

In the Terra workspace **`anvil-developer-work/anvil_release_qc`**, on the **Workflows** tab:

| Workflow | Use it for |
|---|---|
| **`AnVILDataExplorerQC`** (`ade-qc`) | every snapshot: exports through the AnVIL Data Explorer, the route researchers use |
| **`TdrQC`** (`tdr-qc`) | datasets too large for the ADE export to succeed: exports straight from TDR; no Azul token |

To launch one:

1. Open the workflow and choose **Run workflow(s) with inputs defined by data table**, root entity type
   **`anvil<N>_qc`**.
2. Click **Select Data** and pick the snapshot rows to run, or one of the **`anvil<N>_qc_set`** sets to
   run all of its snapshots.
3. Check that the inputs and outputs match the production configs in [`wdl/`](wdl/)
   (`anvil_data_explorer_qc.inputs.json` / `.outputs.json`, `tdr_qc.inputs.json` / `.outputs.json`).
   They read `snapshot_id` and `catalog` from each row and write the results back to it.
4. **Launch**. Each snapshot runs as its own workflow.

If a workflow isn't in the workspace yet, import it from Dockstore (`AnVILDataExplorerQC` or `TdrQC`,
from this repo), then upload the matching `*.inputs.json` and `*.outputs.json` from [`wdl/`](wdl/) in the
workflow's inputs and outputs tabs.

### Check the results

Each run writes its results to its row in `anvil<N>_qc`, in columns prefixed `ade_` or `tdr_`:

- **`ade_qc_passed`** / **`tdr_qc_passed`**: sort or filter on this to find failures.
- **`…_qc_exit_code`**: `0` pass, `1` QC failure, `2` stopped before the QC (a controlled snapshot
  without the opt-in, an Azul reindex in progress, an expired Azul token, or a setup problem; usually
  fine to rerun once fixed).
- **`…_qc_report`**: the readable report ([how to read it](docs/overview.md#reading-the-report)).
- **`…_detailed_log`**: the full request/response log.
- **`…_workspace_namespace`** / **`…_workspace_name`**: the workspace the run created. It is **deleted
  when the QC passes** and **kept on a failure** for investigation; delete kept workspaces once you're
  done (they all start with `ops-validation-`).

The checks are count-level: they don't compare row identities or cell values. What that means for
review: [docs/comparison.md](docs/comparison.md).

## More documentation

- [docs/overview.md](docs/overview.md): the AnVIL pipeline, what each command checks, reading the report, the security model.
- [docs/operator_onboarding.md](docs/operator_onboarding.md): credentials, access, and troubleshooting errors.
- [docs/release_table.md](docs/release_table.md): `load-release-table` in detail.
- [docs/running_locally.md](docs/running_locally.md): running `ade-qc` / `tdr-qc` from your machine instead of Terra, and `--verify-auth`.
- [wdl/README.md](wdl/README.md): the WDLs, their inputs and outputs, and publishing the Docker image.
- [docs/comparison.md](docs/comparison.md): what the comparison checks, and its limits.
- [docs/development.md](docs/development.md): repo layout, tests, releasing (maintainers).
- [docs/export_import_flow.md](docs/export_import_flow.md) and [docs/tdr_export_flow.md](docs/tdr_export_flow.md): the two export flows, API call by API call.
- [docs/services.md](docs/services.md): service registry (repos, OpenAPI specs, per-tier URLs).
- [docs/risk_register.md](docs/risk_register.md): tracked project risks.
- [docs/capturing_http_traffic.md](docs/capturing_http_traffic.md): capturing and scrubbing HTTP traffic when an API changes.
- [docs/qc_batch_runner.md](docs/qc_batch_runner.md): `qc-batch-runner`, a CLI that launches many QC workflows with a concurrency cap (not part of the standard process).
- [`CLAUDE.md`](CLAUDE.md): architecture, design decisions, conventions.
