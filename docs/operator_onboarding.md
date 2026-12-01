# Onboarding a new operator

This guide is for a teammate who will **run AnVIL data-release QC** — the `anvil-release-qc` pipelines
(`ade-qc` / `tdr-qc`). For install and the release QC steps, start with the [README](../README.md); this
doc focuses on the **credentials, access, and verification** an operator needs to get set up cleanly.

## Read this first: access is Terra's, not the tool's

The tool keeps **no list of allowed users**. At startup it resolves your active credentials to your Terra
user (via Sam) and **logs** who is running; everything you can actually do is decided by your own Terra
permissions:
- access to the **QC workspace** `anvil-developer-work/anvil_release_qc` (holds the release data tables
  and runs the QC workflows),
- the **`anvil-developer-work`** billing project (where QC workspaces are created) and BigQuery access in
  **`terra-ec38e08d`** (where BigQuery jobs run) — the prod defaults,
- and, for **controlled datasets**, the relevant NIH/dbGaP access to the data.

**So enabling an operator = granting those Terra permissions.** Nothing in this repo needs to change.

**Two different Terra workspaces are involved — don't confuse them:**
- **The QC workspace** (`anvil-developer-work/anvil_release_qc`) — one long-lived workspace that holds
  each release's QC **data table** (`anvil<N>_qc`, built by `load-release-table`) and where the QC
  **workflows run** (and where the `qc-batch-runner` submits them). Running workflows there requires
  **write/compute access** (Writer-with-compute or Owner). The direct `ade-qc` / `tdr-qc` CLI does **not**
  use it at all — so a less-privileged account can still run the direct CLI (e.g. to test open-access
  data) without access to it.
- **The per-run Analysis Workspace** — **every** QC run (whether via the runner *or* the direct CLI)
  creates a **new, real, retained** Terra Analysis Workspace (named like
  `ops-validation-qc_anvil_<ade|tdr>_<snapshot>_<timestamp>`) that receives the exported data and is where you
  inspect the results. **These accumulate — one per run — and are yours to clean up periodically:** delete
  the ones you no longer need (the `ops-validation-` name prefix makes them easy to find and bulk-select). This is a
  known, expected operational cost — see [risk_register.md](risk_register.md) **R4**.

## Setup steps

1. **Terra access.** Get your Terra account granted the permissions listed above (billing project,
   BigQuery project, the `anvil_release_qc` QC workspace, and controlled-data access for any controlled
   datasets you'll QC).

2. **Google credentials (ADC).** `gcloud auth application-default login` as your tier account. **Recommended:**
   save a **per-tier ADC file** and set `adc_credentials_file` in the optional local config, so the tool is *pinned* to that
   identity and **decoupled from your day-to-day `gcloud` account** (copy
   `~/.config/gcloud/application_default_credentials.json` to the per-tier path).
   - Credentials are loaded **once at startup and held in memory**, so you can **switch your ambient
     `gcloud`/ADC freely mid-run** — just don't `revoke` the account the run started with.
   - The saved ADC's refresh token is long-lived but subject to your org's Google **session/reauth
     policy**; it lapses eventually → re-run `gcloud auth application-default login` and re-save the
     per-tier file. (An expired credential produces a clear "re-login" message, not a stack trace.)

3. **Optional local config (`config/config.yaml`, gitignored).** Not required for prod — billing defaults to
   `anvil-developer-work` / `terra-ec38e08d`. Copy `config/config.example.yaml` if you want to save local
   settings: `adc_credentials_file`, the batch runner's `qc_workspace_name` (`anvil_release_qc`; else
   pass `--qc-workspace-name`), or billing overrides (required for **dev**, which has no defaults — or pass
   `--billing-project` / `--billing-google-project-id`).

4. **Azul token (needed for `ade-qc` and any controlled-access data).** Get one from the Azul Swagger UI
   (prod: <https://service.explore.anvilproject.org/swagger/index.html>; dev:
   <https://service.anvil.gi.ucsc.edu/swagger/index.html>): click **Authorize** and sign in, run the first
   `GET` method (**Try it out**, **Execute**), and copy the value after `Authorization: Bearer` in the
   **Curl** box. The token is for **whichever Google account you sign in as**, so make sure that's your
   tier account. Upload it to
   `gs://fc-secure-886bea29-8c4e-4568-920a-a8cfee18e659/azul_token/<username>.txt` (`<username>` = your
   Terra email before the `@`; you need write access to that bucket), e.g. with the token on your
   clipboard: `pbpaste | gcloud storage cp - gs://…/azul_token/<username>.txt`. Full steps:
   [README → Upload your Azul token](../README.md#2-upload-your-azul-token). Every `ade-qc` run you start —
   locally, as a Terra workflow, or via the batch runner — reads it from there. The token is short-lived
   (~1 h) and is manually refreshed periodically during long runs. (Open-access-only runs need no token.)

## Verify your setup — `--verify-auth`

Before your first real run, confirm everything is wired up — **side-effect-free, no submissions:**

```bash
qc-batch-runner --tier <t> --table <table> --pipeline ade_qc --verify-auth   # batch runner
anvil-release-qc ade-qc --snapshot-id <id> --tier <t> --verify-auth             # a pipeline
```

It prints `✓ AUTH VERIFIED — operating as <you>; workspace … reachable; … Azul token …` on success, or
fails fast telling you exactly what's missing. This is the quickest way to shake out an incomplete setup.

## Troubleshooting — what the friendly errors mean

| Message | Cause | Fix |
|---|---|---|
| "Could not resolve the Terra user from Sam" | the credentials aren't a registered Terra user on this tier (e.g. dev credentials against prod) | sign in with your Terra account for that tier |
| "Tier 'dev' has no built-in default for …" | a dev run with no billing values | pass `--billing-project` / `--billing-google-project-id` (or set them in the local config) |
| "Could not authenticate … credentials … missing or expired" | ADC missing/expired | `gcloud auth application-default login` as the tier account, then re-save the per-tier file |
| "Access denied (HTTP 403) to Terra workspace …" | your account isn't shared on the workspace | ask the workspace owner to grant you access |
| `operating as` shows the **wrong** account | wrong `adc_credentials_file`, or logged in as the wrong account | point `adc_credentials_file` at the right account (or re-login) |
| Azul token rejected / wrong account | the token was copied while signed in to Swagger as the wrong Google account, or it expired | sign in to the Azul Swagger UI as your tier account, copy a fresh token, and upload it again |
| `ade_qc` exits **2** with "Azul is (re)indexing…" (or an import "not found, or file was empty") | the ADE/Azul catalog is mid-(re)index → manifests are empty/incomplete | **wait** for the reindex to finish, then re-run — idempotency retries only the failures; check `GET …/health/progress`. See [qc_batch_runner.md → Azul reindexing](qc_batch_runner.md#azul-reindexing) |

## See also

- [README](../README.md) — setup and the release QC steps.
- [running_locally.md](running_locally.md) — running `ade-qc` / `tdr-qc` from the CLI.
- [qc_batch_runner.md](qc_batch_runner.md) — the batch runner (auth pacing, running under load).
- [services.md](services.md) — per-tier service endpoints.
- [risk_register.md](risk_register.md) — **R7** (Azul token), **R8** (controlled-access / DMI).
