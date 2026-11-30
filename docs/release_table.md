# Loading a release's data table from the tracking sheet (`load-release-table`)

Each AnVIL release is QC'd from one Terra data table, `anvil<N>_qc`, with one row per snapshot. The
`load-release-table` command builds that table from the AnVIL release-tracking Google Sheet, so it
doesn't have to be assembled by hand.

## What it does

1. Opens the sheet (default
   [`1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs`](https://docs.google.com/spreadsheets/d/1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs/edit?gid=187179274#gid=187179274))
   and reads the **`AnVIL Prod`** tab with pyops `GoogleSheets`. The headers are in **row 2**.
2. Selects every row whose **`Anvil<N>`** column is exactly `1` (`Anvil1` ... `Anvil16` ..., one column
   per release).
3. Upserts those rows into table **`anvil<N>_qc`** of the workspace (default
   **`anvil-developer-work/anvil_release_qc`**) with pyops
   `TerraWorkspace.upload_metadata_with_batch_upsert`:

| Data-table column | Value |
|---|---|
| `anvil<N>_qc_id` (the row id) | the sheet's `Snapshot UUID` |
| `catalog` | `anvil<N>` |
| `first_release` | `First Release` |
| `public` | `Public` |
| `schema_version` | `Schema Version` |
| `snapshot_id` | `Snapshot UUID` |
| `snapshot_name` | `Snapshot Name` |

Headers are matched ignoring case and any parenthetical note, so `Snapshot Name (duplicate, invalid
name)` matches `Snapshot Name`. Values are copied as text, as they appear in the sheet.

It is an **upsert**: rows already in the table are updated and new ones added; rows are **never
deleted**. A snapshot that was removed from the release in the sheet stays in the table until it is
deleted in Terra.

It **fails without uploading anything** (exit 1) when:
- the tab has no `Anvil<N>` column, or is missing one of the columns above;
- no row has `Anvil<N>` = 1;
- a selected row has no `Snapshot UUID`, or two selected rows share one.

## Running it locally

Reading the sheet needs Google credentials with the **Sheets scope**, which a plain
`gcloud auth application-default login` does not grant. Sign in once with the scope added:

```bash
gcloud auth application-default login --scopes=openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/spreadsheets
```

(The extra scope doesn't affect the other commands.) Then:

```bash
anvil-release-qc load-release-table --release 16 --dry-run   # read the sheet and log the rows only
anvil-release-qc load-release-table --release 16             # upload table anvil16_qc
```

Options: `--sheet <id or URL>`, `--worksheet <tab>`, `--billing-project <namespace>`,
`--workspace-name <name>`, `--tier` (default prod). The sheet is read with the ambient Google ADC (not
a per-tier `adc_credentials_file` from the local config); the Terra upload uses the tier's credentials,
like the other commands.

## Running it in Terra (`load_release_table.wdl`)

The `LoadReleaseTable` workflow (Dockstore entry `LoadReleaseTable`) runs the same command. Inputs:
`release` (required), and the optional `sheet`, `worksheet`, `billing_project`, `workspace_name`,
`dry_run` with the defaults above. Run it **without** a data table (it isn't per-row). The task fails if
the load fails; the full log is on the task's stderr and, on success, in the `release_table_log` output.

The workflow runs as the submitter's **pet service account**, which must be able to **read the sheet**
(share the sheet with the pet service account, or with the submitter's Terra proxy group) and **write the
workspace's data tables** (writer on the target workspace).
