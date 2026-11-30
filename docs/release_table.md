# Loading a release's data table from the tracking sheet (`load-release-table`)

Each AnVIL release is QC'd from one Terra data table, `anvil<N>_qc`, with one row per snapshot. The
`load-release-table` command builds that table from the AnVIL release-tracking Google Sheet, so it
doesn't have to be assembled by hand.

## What it does

1. Opens the sheet (default
   [`1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs`](https://docs.google.com/spreadsheets/d/1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs/edit?gid=187179274#gid=187179274))
   and reads the **`AnVIL Prod`** tab with pyops `GoogleSheets`, as the ops Sheets service account (see
   [Access](#access)). The headers are in **row 2**.
2. Selects every row whose **`anvil<N>`** column is exactly `1` (`anvil1` ... `anvil16` ..., one column
   per release; matched ignoring case). Per the sheet's conventions, `0` means requested but removed and
   blank means not requested, so neither is loaded.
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
- the tab has no `anvil<N>` column, or is missing one of the columns above;
- no row has `anvil<N>` = 1;
- a selected row has no `Snapshot UUID`, or two selected rows share one.

## Access

The sheet is read as **`google-sheets-sa@ops-team-metrics.iam.gserviceaccount.com`**, whose key is in
the Secret Manager secret `projects/ops-team-metrics/secrets/sheets_sa` (`--sheets-sa-secret`).
A personal sign-in can't be used: Google blocks gcloud's sign-in from asking for
the Sheets scope ("This app is blocked"). So:

- the **sheet must be shared** with that service account (Viewer is enough);
- whoever runs the command must be able to **access the secret** with their own Broad account: the
  **Secret Manager Secret Accessor** role (`roles/secretmanager.secretAccessor`) on secret `sheets_sa` in
  project `ops-team-metrics`. Basic Viewer/Editor/Owner roles can't read a secret's value. The grant
  command is in the [README](../README.md#loading-a-releases-data-table);
- they also need **writer** access to the target workspace, to write its data tables.

The key is read at run time and never logged; the log names only the service account. To read the
sheet as your own ADC instead (it then needs the Sheets scope), pass `--sheets-sa-secret ''`.

## Running it locally

It runs only locally (setup steps in the [README](../README.md#loading-a-releases-data-table)). Your
normal `gcloud auth application-default login` is enough (it covers the secret and Terra):

```bash
anvil-release-qc load-release-table --release 16 --dry-run   # read the sheet, log the row count only
anvil-release-qc load-release-table --release 16             # upload table anvil16_qc
```

Options: `--sheet <id or URL>`, `--worksheet <tab>`, `--sheets-sa-secret <secret version>`,
`--billing-project <namespace>`, `--workspace-name <name>`, `--tier` (default prod).

Output is INFO-level console logging (`INFO: <time> : <message>`): who you are running as, the service
account reading the sheet, how many snapshots are marked for the release, and the upload result. It
writes no log file and does not log individual rows or the upload request.

## Why there is no WDL

A Terra workflow's VMs run in the workspace's Google project. `anvil-developer-work`'s projects are in a
VPC Service Controls perimeter, whose VMs reach Google APIs only through the restricted endpoint, and
the Sheets API isn't available there (the run fails with "The service you are trying to access is not
available on Google's Restricted VIPs"). Running from a workspace outside the perimeter would work, but
the command is short and once per release, so it runs locally.
