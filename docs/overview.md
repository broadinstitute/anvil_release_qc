# Overview: what anvil-release-qc is, what it checks, and how it stays safe

The [README](../README.md) covers only how to run a release's QC. This page has the background:
the AnVIL pipeline it verifies, what each command checks, how to read a report, and the security model.

## The pipeline it verifies

AnVIL hosts hundreds of biomedical datasets, each combining relational tabular data with cloud file
blobs. Every dataset is released to researchers through a four-system pipeline:

```
ADSW  ──ingestion──▶  TDR  ──indexing──▶  ADE  ──PFB export──▶  AW
```

- **ADSW**: AnVIL Data Submittal Workspace, the Terra workspace where a submitter's tabular + file data lands.
- **TDR**: Terra Data Repository. The dataset is ingested here and exposed as a **snapshot**, the **source of truth** for QC.
- **ADE**: AnVIL Data Explorer. Indexes the dataset and exports it as **PFB**.
- **AW**: Analysis Workspace, a researcher's Terra workspace that receives the export.

## Why it exists

With hundreds of datasets, release verification done by hand doesn't scale, and the stakes are high:
data can be **silently lost** between systems, and **controlled-access metadata must stay protected**.
This tool replaces the manual checks with API-driven automation that:

- treats the **TDR snapshot as the source of truth** and compares each downstream copy against it,
- runs **fail-closed**: it proceeds only when it can prove a dataset is open-access, unless
  controlled-access is explicitly enabled (see [Security model](#security-model)),
- produces a clear PASS/FAIL report on every run, suitable for batch use across many datasets.

## The commands

| Command | What it does | Pipeline hop |
|---|---|---|
| **`ade-qc`** (`anvil_data_explorer_qc.wdl`) | exports a snapshot into a new Analysis Workspace through the **ADE/Azul** export, then checks that workspace against the snapshot (tables, rows, columns, auth domain) | TDR → ADE → AW |
| **`tdr-qc`** (`tdr_qc.wdl`) | the same end result through a **direct TDR export** (no ADE/Azul), for very large datasets that fail the ADE export | TDR → AW |
| **`azul-login`** | captures your Azul token and uploads it to the token bucket, where `ade-qc` runs read it | (auth) |
| **`load-release-table`** | builds a release's `anvil<N>_qc` data table, and its `anvil<N>_qc_set` batches, from the release-tracking sheet ([release_table.md](release_table.md)) | (setup) |

The flows themselves, endpoint by endpoint: [export_import_flow.md](export_import_flow.md) (`ade-qc`) and
[tdr_export_flow.md](tdr_export_flow.md) (`tdr-qc`). Running the commands locally rather than as Terra
workflows: [running_locally.md](running_locally.md).

## What it checks, and what it doesn't

The comparison is organized into **four tiers of increasing depth**:

- **T1, table parity** *(now)*: every expected table is present (1:1).
- **T2, row & column counts** *(now)*: row counts match per table, and no column is dropped.
- **T3, row identity** *(deferred)*: the *same* rows are present (id-set parity).
- **T4, cell values** *(deferred)*: cell-by-cell value comparison.

The release flow also verifies the **authorization domain**. Expected differences are normalized away
so they don't cause false failures: empty source tables/columns Terra drops on import, TDR system tables
(`datarepo_row_ids`), and import-added tables (the DUOS registration record). Tables the import does not
carry are **skipped** and noted in the report rather than failed: `file_inventory`, and any table with
more than **350,000 rows**.

Because today's checks are **count-level (T1–T2)**, equal counts do not prove the *same* rows or values
are present, so for high-stakes datasets **human review still matters**.

Full detail, the normalizations, and the **"Limitations & where human review matters most"** list:
[comparison.md](comparison.md).

## Reading the report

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

- The first line is the headline **PASS / FAIL**; each table is marked **`OK`** or **`XX`**.
- **`rows A -> B`** compares the reference (TDR, left) to the candidate (AW, right); **`cols(ne)`**
  compares TDR's non-empty column count to the AW's (Terra may add columns, never drop them).
- **"excluded" / "SKIPPED"** lines list tables intentionally not compared, with the reason. `SKIPPED`
  covers `file_inventory` (never imported) and any table over **350,000 rows** (too large for Terra to
  import); skipped tables never fail the QC.
- After the verdict, the report has a stage-timing line and the snapshot's data volume
  (`total_table_count=… | total_row_count=… | total_value_count=…`).

## Security model

A controlled-access PFB **signed URL** grants direct access to an NIH study's controlled data;
mishandling one is a Federal Data Management Incident (DMI). The tool is built **fail-closed** around
that risk:

1. **Consent gate**: by default the pipeline proceeds only when the snapshot's `consentCode` is exactly
   **`NRES`** (open-access); anything else, including empty or unknown, is blocked **before any signed URL
   is generated**. Controlled-access requires the explicit opt-in below.
2. **Signed-URL containment**: the PFB signed URL is a guarded value with a single reveal point (the
   import hand-off); it cannot be logged or printed.
3. **Same-tier hand-off verification**: the signed URL is only ever delivered to the expected,
   same-tier import service and storage bucket.
4. **Bearer-token host-pinning**: each service token is only ever sent to its own HTTPS host.

**Controlled-access** was reviewed and **approved by the Broad security team** (no restrictions, all
AnVIL data). It's enabled by an **explicit, default-off opt-in**, `--allow-controlled-access` (CLI) /
`allow_controlled_access` (WDL input), so the default stays fail-closed and every controlled-access run is
a deliberate, audit-logged choice; layers 2–4 apply regardless. The production method configs set it to
`true` (see [wdl/README.md](../wdl/README.md#production-inputs-no-workspace-data-needed) for why that is
safe). Controlled `ade-qc` runs also need an Azul token, uploaded by `anvil-release-qc azul-login` to
`gs://<azul_token_bucket>/azul_token/<username>.txt` and read from there by each run.

See [`src/anvil_release_qc/safety.py`](../src/anvil_release_qc/safety.py) and risk **R8** in
[risk_register.md](risk_register.md).

## Status

Validated end-to-end against **production** for **open-access and controlled-access** datasets: the
`TDR → ADE → AW` release export (and the direct `TDR → AW` export) is under automated QC.
Controlled-access is security-team approved and enabled by a default-off opt-in. Licensed under
[`LICENSE`](../LICENSE).
