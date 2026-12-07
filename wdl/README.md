# Deploying anvil-release-qc (Docker + WDL)

The same code that runs locally and in notebooks ships as a Docker image and runs non-interactively in
Terra via the WDL workflows here. The image is **code-only** — no config, no secrets; everything
sensitive is supplied at run time.

## 1. Publish the image to Google Artifact Registry (GAR)

The image is published to GAR and referenced by the workflows below:

```
us-central1-docker.pkg.dev/operations-portal-427515/anvil-qc/anvil-release-qc:<tag>
```

**One-time setup** (per project):

```bash
gcloud services enable artifactregistry.googleapis.com --project operations-portal-427515
gcloud artifacts repositories create anvil-qc \
  --repository-format=docker --location=us-central1 --project=operations-portal-427515 \
  --description="anvil-release-qc images"
gcloud auth configure-docker us-central1-docker.pkg.dev   # let docker push to GAR
```

### Releasing a new version (automated)

Images are built and pushed by GitHub Actions — no hand-edited tags:

1. **In your pull request**, bump the version once:

   ```bash
   scripts/bump-version.sh patch    # or minor / major
   ```

   It reads the current version from `pyproject.toml` and writes the new one to `pyproject.toml`, the
   `docker` default in both WDLs, and the `*.inputs.example.json` files. Commit the result. (The package's
   `__version__` is read from the installed metadata, so it needs no edit.)
2. **The PR check** ([`check-version.yml`](../.github/workflows/check-version.yml)) fails if the PR
   changes anything shipped (`src/`, `Dockerfile`, `requirements.txt`, `pyproject.toml`, `wdl/*.wdl`)
   without a higher, unreleased version. Docs/tests-only PRs need no bump.
3. **On merge to `dev`**, [`publish-image.yml`](../.github/workflows/publish-image.yml) builds the
   `linux/amd64` image (Terra/Cromwell's platform), pushes `:<version>` and `:sha-<commit>`, and creates
   the `v<version>` git tag and GitHub release. A merge that doesn't change the version publishes nothing.
4. **Dockstore** re-syncs the WDLs from GitHub, and the production `*.inputs.json` don't set `docker`,
   so Terra runs the new image's WDL default on the next submission — **no method-config edits**.
   (Refresh the method in Terra if it doesn't pick up the new WDL version automatically.)

**Test image from an unmerged branch:** in GitHub, **Actions → Publish image → Run workflow**, pick the
branch. It pushes `:<version>-<branch>-<short commit>` (never the release tag) and prints the full image
reference in the run summary — paste it into the workflow's `docker` input in Terra. From the command line:
`gh workflow run publish-image.yml --ref <branch>`. (The button appears once the workflow is on `dev`.)

**CI settings** (GitHub → Settings → Secrets and variables → Actions):
- **Secret `OPS_ARTIFACT_REGISTRY_SVC_ACCOUNT`** — the JSON key of
  `ops-artifact-registry-svc@operations-portal-427515.iam.gserviceaccount.com` (project-level
  `roles/artifactregistry.writer`), the same pattern as `ops-terra-utils`.
- **Variables** (not secrets, so the image reference isn't masked as `***` in the run summary):
  `ARTIFACT_REPO` = `us-central1-docker.pkg.dev/operations-portal-427515/anvil-qc` and
  `GCP_PROJECT_ID` = `operations-portal-427515`. If the registry ever moves, also update the image path
  in the WDL `docker` defaults, the `*.inputs.example.json` files and `scripts/publish-image.sh`.

**Manual fallback** (e.g. CI unavailable) — builds and pushes from your machine, tag defaulting to the
`pyproject.toml` version:

```bash
scripts/publish-image.sh             # or pass an explicit tag: scripts/publish-image.sh 0.3.8-mytest
```

**Grant Terra read access (private repo).** Terra runs each workflow as a per-user *pet service
account*; for Cromwell to pull a private image, that identity needs `reader` on the repo. Replace
`<TERRA_IDENTITY>` with your pet service account or proxy group (see Terra's "import a Docker image
from a private GCR/GAR" docs):

```bash
gcloud artifacts repositories add-iam-policy-binding anvil-qc \
  --location=us-central1 --project=operations-portal-427515 \
  --member="<TERRA_IDENTITY>" --role="roles/artifactregistry.reader"
```

This published reference is the **default `docker` input** for every workflow, so you only override it
to run a different tag (e.g. a branch test image).

## 2. The workflows

| WDL | CLI command | Purpose |
|---|---|---|
| `anvil_data_explorer_qc.wdl` | `ade-qc` | Full export/import + QC via the **ADE/Azul** export: export a TDR snapshot to a **new** Analysis Workspace and verify it. Open-access by default; controlled-access via the opt-in. |
| `tdr_qc.wdl` | `tdr-qc` | Same QC via a **direct TDR export** (no ADE/Azul) — for very large datasets that fail ADE export. **No Azul token needed** (Terra creds throughout). Open-access by default; controlled-access via the opt-in. |

> **Renamed:** `anvil_data_explorer_qc.wdl` was formerly `ade_qc.wdl`, and its workflow is now
> **`AnvilDataExplorerQc`** (was `AdeQc`), so every input/output key is `AnvilDataExplorerQc.*`. An
> existing Terra method config built from the old file must be **re-imported** (Dockstore
> `AnVILDataExplorerQC` now points at the new path) and its inputs/outputs re-applied from
> `anvil_data_explorer_qc.inputs.json` / `.outputs.json`. The CLI command is unchanged (`ade-qc`), as are
> the `ade_*` data-table columns and the batch runner's `--pipeline ade_qc`.

Each workflow has **two** committed config sets (see [§3](#3-runtime-model-credentials--config)):
- **`*.inputs.example.json`** — a safe, standalone illustration: literal placeholders, `allow_controlled_access: false`, womtool-validatable. Start here to learn the input shape.
- **`*.inputs.json` + `*.outputs.json`** — the **actual production** Terra method-config (the configs in use in `anvil-developer-work/anvil_release_qc`), abstracted via Workspace Data + data-table references so they carry **no secrets or bucket paths** and are portable to any workspace that defines the required Workspace Data keys and data-table columns.

## 3. Runtime model (credentials & config)

- **ADC = the ambient Terra runtime service account** (no key file). The CLI resolves that pet SA to
  its **owning human Terra user** via Sam (`/api/users/v2/self`) and **logs** both for the audit trail.
  There is **no allowlist**: anyone who can submit the workflow may run it, and what they can actually
  read or create is decided by their own Terra / TDR / Azul permissions.
- **No config file.** The WDLs take the two billing values as **optional inputs with prod defaults**:
  - **`billing_project`** (default **`anvil-developer-work`**) — the Terra billing project = workspace
    namespace that `ade-qc`/`tdr-qc` create QC workspaces under.
  - **`billing_google_project_id`** (default **`terra-ec38e08d`**) — a real Google Cloud Project ID (a
    Terra **Workspace** Google Project ID) that BigQuery jobs run in / are billed to; **not** the Terra
    billing project. `--verify-auth` preflights BigQuery access to it.

  Override both for a **dev** run — the defaults are prod values, and the CLI refuses to borrow them for
  dev (no built-in dev defaults).
- **`ade-qc` is open-access by default**: Azul is queried anonymously (the consent gate enforces
  `consentCode == "NRES"`), so **no Azul token is needed**.
- **`tdr-qc` never touches Azul** — it exports directly from TDR using the runtime Terra credentials, so
  it needs **no Azul token at all** (no `azul_token` input), for open- *and* controlled-access. Controlled
  data uses the same default-off `allow_controlled_access` opt-in as `anvil_data_explorer_qc.wdl` (the
  runtime identity's own Terra access must cover the controlled data — TDR `/export` 403s otherwise; the import applies the
  snapshot's auth domain, verified by the QC check — see [`docs/tdr_export_flow.md`](../docs/tdr_export_flow.md)).
  Simpler inputs than `anvil_data_explorer_qc.wdl` (no `catalog`, no `azul_token`).

### Production inputs (no Workspace Data needed)

The production `*.inputs.json` need **no Workspace Data keys**. The `snapshot_id` and — for `ade-qc` —
the `catalog` come from the per-release **data table**; `tier` is a non-sensitive literal; the
billing inputs, `azul_token_bucket` and **`docker`** are left at their defaults — `docker` deliberately,
so each release's WDL default is used without editing the method config
(`tests/test_wdl_versions.py` enforces this). So the committed
`*.inputs.json` contain no tokens, and the same file runs across releases and in any workspace with the
data-table columns (see §4). (The old `anvil_data_qc_config` and `anvil_data_qc_azul_token` Workspace Data
keys are no longer used and can be deleted.)

**Azul token location.** `ade-qc` reads the Azul token of **whoever submitted the workflow** from
`gs://<azul_token_bucket>/azul_token/<username>.txt`, where `<username>` is that person's Terra email
before the `@` (resolved via Sam from the workflow's pet service account — e.g. `samn@broadinstitute.org`
→ `azul_token/samn.txt`). `azul_token_bucket` defaults to `fc-secure-886bea29-8c4e-4568-920a-a8cfee18e659`
(a secure Terra workspace bucket). `anvil-release-qc azul-login` uploads your token there. Only
controlled-access snapshots need it: for those, a missing token, one that can't be read, or one with
< 10 min left aborts the run with exit code **2** (retryable). Open-access snapshots call Azul
anonymously when the token is missing or unusable.

These files are Terra **method-config** exports, so values use Terra's serialization: attribute
references and Boolean/numeric **expressions** appear as `"${…}"` strings — e.g.
`"${this.snapshot_id}"`, `"${this.catalog}"`, `"${true}"` —
while plain **String** literals (e.g. `tier`) stay unwrapped. (An empty `"${}"` is just an optional
input left blank in the UI — strip those.) The `workspace.`/`this.` references resolve only inside Terra;
they are **not** standalone Cromwell inputs, so use the `*.inputs.example.json` (literal values) for
womtool — see [§5](#5-validate-wdl-changes-locally).

**Production vs. example — `allow_controlled_access`.** The example files keep `allow_controlled_access:
false` (the safe default, so "off unless you mean it" is what a reader sees first); the production
`anvil_data_explorer_qc.inputs.json`/`tdr_qc.inputs.json` honestly show **`true`**. This is deliberate and **security-team
approved** (all AnVIL data, 2026-06). Committing `true` does **not** weaken the safety model: the
code/WDL default stays `false`, and the flag is **not itself an access grant** — access still requires the
operator's own Terra credentials to cover the data (TDR/Azul `403` otherwise), plus a valid Azul token for
`ade-qc`, and safety layers 2–4 apply on every run. Worst case is benign (a controlled config pointed at
open-access data just permits it + logs the audit `WARNING`; pointed at data you can't access, it 403s).
Versioning the `true` makes the controlled-access posture **auditable** rather than a hand-set, unversioned
Terra value. This flag is kept an **explicit literal** (not a `workspace.` attribute) precisely because
it's a safety setting you want readable in the versioned config.

### Controlled-access (`ade-qc` only)

Controlled-access is **security-team approved** (no restrictions — all AnVIL data) and gated behind an
explicit, default-off opt-in. To QC a controlled-access snapshot:

1. **Mint a fresh Azul token** locally: `anvil-release-qc azul-login --tier prod` (controlled data needs a
   token; it lasts ~1 h). It validates the token and **uploads it** to
   `gs://<azul_token_bucket>/azul_token/<username>.txt` (your account needs write access to the bucket).
2. **Set `allow_controlled_access = true`** on `anvil_data_explorer_qc.wdl` and submit the workflow
   **as yourself** — it reads the token for the submitting user. The run then permits any `consentCode`
   and logs a controlled-access audit `WARNING`.

**Batch + token timing:** the token is used only at each run's *early manifest step* (the long import
runs on the auto-refreshing ADC), and each controlled-access run pre-checks ≥10 min remaining. So launch the data-table
rows **together, soon after minting the token** (e.g. ~5 at a time) and one fresh token covers the
batch. The token is never a workflow input, so it never appears in submission metadata.

## 4. Outputs & failure triage

Every workflow runs to completion and emits the outputs below. Each output name carries the flow's
prefix — **`ade_`** for `anvil_data_explorer_qc.wdl`, **`tdr_`** for `tdr_qc.wdl` (e.g.
`AnvilDataExplorerQc.ade_qc_passed`, `TdrQc.tdr_qc_passed`) — and the production `*.outputs.json` write
each to the data-table column of the same name.

| Output | Meaning |
|---|---|
| `<prefix>_qc_passed` (Boolean) | the headline result — **sort/filter this column** in your data table to find failures |
| `<prefix>_qc_exit_code` (Int) | `0` = PASS, `1` = QC failure (the workspace does not match the snapshot), `2` = not run: safety abort (e.g. a controlled snapshot without the opt-in, an Azul reindex, a controlled snapshot whose token is missing or expiring) **or a preflight/config failure** (e.g. a misconfigured `billing_google_project_id`), `3` = did not finish: the export/import failed or timed out, or a service call errored (no QC verdict). `qc-batch-runner` reads it to classify each run |
| `<prefix>_qc_report` (File) | the human-readable comparison report (ends with the stage-timing summary line); for exit codes 2 and 3, an `Overall QC — NOT RUN` / `DID NOT FINISH` line with the reason instead |
| `<prefix>_detailed_log` (File) | the full redacted request/response log |

**Run timing and data volume** are no longer WDL outputs (so they are not written to the data table). The
`ade-qc` / `tdr-qc` task still runs the same steps and surfaces them in the files it does emit: the
stage-timing summary line and the snapshot data-volume line (`total_table_count=… | total_row_count=… |
total_value_count=…`) are appended to `<prefix>_qc_report`, and the run times are in `<prefix>_detailed_log`. See
[`docs/comparison.md`](../docs/comparison.md).

The created **Analysis Workspace** the flow exports/imports into (empty if
no workspace was created, e.g. a dry run or a pre-import failure; **present even on a failed import**).
**The workspace is deleted automatically when the QC reports no validation errors** (so on a passing row
these columns name a workspace that no longer exists); on a QC failure or a failed import it is retained as-is
for investigation. Set the **`keep_workspace`** input (CLI `--keep-workspace`, default `false`) to keep it even after a pass. As data-table columns:

| Output | Meaning |
|---|---|
| `<prefix>_workspace_namespace` (String) | the workspace's Terra billing project (= `terra_billing_project`) |
| `<prefix>_workspace_name` (String) | the workspace name (`ops-validation-<flow>_<snapshot>_<YYYYMMDDHHMM>`) |

Having these in the table lets you **find a retained workspace to investigate** (e.g. one whose import
outran the wait), **discover another operator's run** (the workspace is
owner-only by default — see who created it, then request access for manual/automated follow-up), and
**bulk-clean-up** the retained (failed-run) workspaces (see R4).

The task **always succeeds** so the report is always produced (a *failed* Cromwell task delocalizes no
outputs). Identify failures by the `<prefix>_qc_passed` column (and why, by `<prefix>_qc_exit_code`) — no need to open each report.
(QC comparison time is intentionally *not* reported — it's quick and not a user-experienced delay.)

### One data table per release, shared by `ade-qc` and `tdr-qc`

The QC workspace (`anvil-developer-work/anvil_release_qc`) holds **one data table per AnVIL release**
— e.g. `anvil16_qc` for anvil16 — so multiple releases' QC results live side by side. The table is built
from the release-tracking sheet by `load-release-table` ([`docs/release_table.md`](../docs/release_table.md)).
Each row is one snapshot; its **input columns** are `snapshot_id`, `snapshot_name`, and **`catalog`**
(the Azul catalog for that release, e.g. `anvil16`), plus the sheet's `first_release`, `public` and
`schema_version`. `ade-qc` reads the catalog from the row (`this.catalog`) rather than a hardcoded
literal, so **one workflow config serves every release**.

The production `*.outputs.json` route **both** `ade-qc` and `tdr-qc` back to that same per-release table;
the prefixed output names let them coexist without collision:

- `ade-qc` → **`ade_*`** columns: `ade_qc_passed`, `ade_qc_exit_code`, `ade_qc_report`, `ade_detailed_log`,
  `ade_workspace_namespace`, `ade_workspace_name`.
- `tdr-qc` → **`tdr_*`** columns: `tdr_qc_passed`, `tdr_qc_exit_code`, `tdr_qc_report`, `tdr_detailed_log`,
  `tdr_workspace_namespace`, `tdr_workspace_name`.
- Durations and data-volume counts are no longer columns (see above); they are in each row's report.

Why one table per release:
- the **inputs are shared** (`snapshot_id` + `snapshot_name` + `catalog`);
- it gives an **at-a-glance overview** of which datasets ran under which pipeline, and their results;
- it supports **qualitative (PASS/FAIL) and quantitative (durations) comparison** between the two export
  routes, and the table **exports to TSV** for spreadsheet graphing/reporting.

## 5. Validate WDL changes locally

Terra runs Cromwell; validate with the matching [womtool](https://github.com/broadinstitute/cromwell/releases)
before pushing (this repo was validated with womtool 92):

```bash
java -jar womtool-92.jar validate wdl/anvil_data_explorer_qc.wdl
java -jar womtool-92.jar validate -i wdl/anvil_data_explorer_qc.inputs.example.json wdl/anvil_data_explorer_qc.wdl
java -jar womtool-92.jar validate wdl/tdr_qc.wdl
java -jar womtool-92.jar validate -i wdl/tdr_qc.inputs.example.json wdl/tdr_qc.wdl
```

Validate `-i` against the **`*.inputs.example.json`** (literal values). The production `*.inputs.json`
use Terra `workspace.`/`this.` references that resolve only inside Terra, so they are not standalone
Cromwell inputs — Terra validates those. A repo test (`tests/test_wdl_versions.py`) separately pins every
committed `anvil-release-qc:<tag>` image reference (WDL defaults + all inputs JSON) to `__version__`.
