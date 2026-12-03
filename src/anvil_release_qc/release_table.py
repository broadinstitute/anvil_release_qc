"""Load one AnVIL release's snapshots from the release-tracking Google Sheet into a Terra data table.

The sheet (default: ``DEFAULT_SPREADSHEET_ID``, tab ``AnVIL Prod``) has one row per TDR snapshot, with its
headers in row 2 and one ``anvil<N>`` column per release (``anvil1`` ... ``anvil16`` ..., a new one per
release). A ``1`` in ``anvil<N>`` (matched ignoring case) means the snapshot is in release N.

For release N this reads every row marked ``1`` in ``anvil<N>`` and upserts it into the table
``anvil<N>_qc`` of the given workspace (default ``anvil-developer-work/anvil_release_qc``), keyed by
``anvil<N>_qc_id`` = the snapshot id -- the table the QC workflows and ``qc-batch-runner`` run against.
With ``with_sizes``, each row also gets the snapshot's size (``SIZE_COLUMNS``), read from TDR + BigQuery,
or ``NA`` plus the reason when it can't be read (e.g. no access) -- so oversized datasets are visible
before any QC run is launched. It then upserts the set table ``anvil<N>_qc_set``: those rows split, in sheet order, into sets of at most
``DEFAULT_SET_BATCH_SIZE`` (150) snapshots, ``anvil<N>_qc_set_1``, ``anvil<N>_qc_set_2``, ... -- so a
release can be launched in Terra one batch at a time (entity type ``anvil<N>_qc_set``).
Reading the sheet uses pyops ``GoogleSheets`` as the ops team's Sheets service account (key read from
Secret Manager, ``DEFAULT_SHEETS_SA_SECRET``), or as the ambient ADC; the upload uses pyops
``TerraWorkspace.upload_metadata_with_batch_upsert`` (an upsert: existing rows are updated, never deleted).
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional

import requests
from google.api_core import exceptions as gexc

from anvil_release_qc.bigquery import snapshot_table_sizes
from anvil_release_qc.clients.tdr import snapshot_bigquery_access
from anvil_release_qc.compare.profile import (
    MAX_IMPORTABLE_TABLE_ROWS,
    NOT_IMPORTED_TABLES,
    TDR_SYSTEM_TABLES,
)
from anvil_release_qc.redaction import redact_text

logger = logging.getLogger("anvil_release_qc")

DEFAULT_SPREADSHEET_ID = "1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs"
DEFAULT_WORKSHEET = "AnVIL Prod"
DEFAULT_WORKSPACE_NAMESPACE = "anvil-developer-work"
DEFAULT_WORKSPACE_NAME = "anvil_release_qc"
# Secret Manager secret holding the key of the ops team's Sheets service account,
# google-sheets-sa@ops-team-metrics.iam.gserviceaccount.com (the sheet must be shared with it). Personal
# ADC can't be used for Sheets: Google blocks gcloud's sign-in from asking for the Sheets scope.
DEFAULT_SHEETS_SA_SECRET = "projects/ops-team-metrics/secrets/sheets_sa/versions/latest"
# Default number of snapshots per ``anvil<N>_qc_set`` row (``--set-batch-size``).
DEFAULT_SET_BATCH_SIZE = 150
# The sheet's header row (1-based); row 1 above it is a title/grouping row.
HEADER_ROW = 2

# Output column -> the sheet header it comes from. Headers are matched exactly, or on the text before
# any parenthetical note (e.g. "Snapshot Name (duplicate, invalid name)" matches "Snapshot Name"),
# ignoring case and surrounding quotes/whitespace -- so editing a header's note doesn't break the load.
SHEET_COLUMNS = {
    "snapshot_id": "Snapshot UUID",
    "snapshot_name": "Snapshot Name",
    "first_release": "First Release",
    "public": "Public",
    "schema_version": "Schema Version",
}


# Snapshot-size columns written with --with-sizes (one value per anvil<N>_qc row). The counts match the
# "Data volume (TDR snapshot)" line each QC run logs: non-system, non-empty tables.
SIZE_COLUMNS = ("total_table_count", "total_row_count", "largest_table_rows", "size_note")
#: Written to the count columns when a snapshot's size can't be read; ``size_note`` gives the reason.
NOT_AVAILABLE = "NA"
#: Snapshots measured at once (each is one TDR call plus two small BigQuery queries).
SIZE_WORKERS = 8


@dataclass(frozen=True)
class SnapshotSize:
    """A snapshot's size, from BigQuery structural metadata (no column values scanned).

    ``total_table_count`` / ``total_row_count`` cover the non-system, non-empty tables (as in each QC
    run's data-volume line). ``largest_table_rows`` is the largest table the import would carry (not
    ``datarepo_row_ids`` or ``file_inventory``): above ``MAX_IMPORTABLE_TABLE_ROWS`` the QC skips it.
    """

    total_table_count: int
    total_row_count: int
    largest_table_rows: int


def measure_snapshot_size(tdr, bq_client, snapshot_id: str) -> SnapshotSize:
    """Look up the snapshot's BigQuery dataset in TDR and count its tables and rows."""
    snapshot = tdr.get_snapshot_info(snapshot_id, info_to_include=["ACCESS_INFORMATION"]).json()
    bq_project, bq_dataset = snapshot_bigquery_access(snapshot)
    sizes = snapshot_table_sizes(bq_client, bq_project, bq_dataset, ignore_tables=TDR_SYSTEM_TABLES)
    rows = {table: n_rows for table, (_, n_rows) in sizes.items() if n_rows > 0}
    imported = [n for table, n in rows.items() if table not in NOT_IMPORTED_TABLES]
    return SnapshotSize(
        total_table_count=len(rows),
        total_row_count=sum(rows.values()),
        largest_table_rows=max(imported, default=0),
    )


def describe_size_error(exc: BaseException) -> str:
    """A short ``size_note`` for a snapshot whose size couldn't be read."""
    if isinstance(exc, requests.exceptions.HTTPError):
        status = getattr(exc.response, "status_code", None)
        if status in (401, 403):
            return f"no access: TDR returned {status}"
        if status == 404:
            return "not found in TDR (404)"
        return f"TDR error {status}"
    if isinstance(exc, gexc.Forbidden):
        return "no access: BigQuery returned 403"
    if isinstance(exc, gexc.NotFound):
        return "BigQuery dataset not found (404)"
    return redact_text(f"error: {type(exc).__name__}: {exc}")[:200]


def add_snapshot_sizes(
    table: "ReleaseTable",
    measure: Callable[[str], SnapshotSize],
    *,
    workers: int = SIZE_WORKERS,
) -> int:
    """Fill ``SIZE_COLUMNS`` on every row of ``table`` with ``measure(snapshot_id)``. Returns how many
    snapshots could not be measured.

    A failure never stops the load: that row gets ``NA`` in the count columns and the reason in
    ``size_note``. Every row gets a value in every size column, so a reload overwrites an older value
    (the upsert never clears a column it isn't given).
    """

    def one(row: dict) -> Optional[str]:
        try:
            size = measure(row["snapshot_id"])
        except Exception as exc:  # any failure -> NA for this snapshot, keep going
            note = describe_size_error(exc)
            row.update(
                total_table_count=NOT_AVAILABLE,
                total_row_count=NOT_AVAILABLE,
                largest_table_rows=NOT_AVAILABLE,
                size_note=note,
            )
            logger.warning("Size of %s (%s): %s", row["snapshot_id"], row["snapshot_name"], note)
            return note
        row.update(
            total_table_count=size.total_table_count,
            total_row_count=size.total_row_count,
            largest_table_rows=size.largest_table_rows,
            size_note="",
        )
        return None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        notes = list(pool.map(one, table.rows))
    failed = sum(1 for note in notes if note is not None)
    measured = [row for row in table.rows if row["size_note"] == ""]
    largest = max((row["total_row_count"] for row in measured), default=None)
    logger.info(
        "Sizes: %d of %d snapshot(s) measured, %d NA. Largest total_row_count: %s. %d snapshot(s) "
        "have a table over %s rows (the QC skips those tables).",
        len(measured),
        len(table.rows),
        failed,
        f"{largest:,}" if largest is not None else "n/a",
        sum(1 for row in measured if row["largest_table_rows"] > MAX_IMPORTABLE_TABLE_ROWS),
        f"{MAX_IMPORTABLE_TABLE_ROWS:,}",
    )
    if failed:
        reasons = Counter(note for note in notes if note is not None)
        logger.warning(
            "NA reasons: %s",
            "; ".join(f"{count} x {note}" for note, count in reasons.most_common()),
        )
    return failed


class ReleaseSheetError(ValueError):
    """The sheet doesn't have the expected layout, or the release's rows are unusable."""


@dataclass(frozen=True)
class ReleaseTable:
    """The Terra data table for one release: its name, id column, and rows (ready to upsert)."""

    release: int
    rows: list[dict]

    @property
    def table_name(self) -> str:
        return f"anvil{self.release}_qc"

    @property
    def id_column(self) -> str:
        return f"{self.table_name}_id"

    def upsert_payload(self) -> dict:
        """The ``table_data`` argument for pyops ``upload_metadata_with_batch_upsert``."""
        return {self.table_name: {"table_id_column": self.id_column, "row_data": self.rows}}

    @property
    def set_table_name(self) -> str:
        return f"{self.table_name}_set"

    @property
    def set_id_column(self) -> str:
        return f"{self.set_table_name}_id"

    @property
    def set_members_column(self) -> str:
        """The set's member-list column; Terra names it ``<member type>s`` (like ``sample_set.samples``)."""
        return f"{self.table_name}s"

    def set_rows(self, batch_size: int = DEFAULT_SET_BATCH_SIZE) -> list[dict]:
        """The ``anvil<N>_qc_set`` rows: the table's rows, in order, in sets of at most ``batch_size``.

        Set ids are ``anvil<N>_qc_set_<k>`` (k from 1, zero-padded to the same width so they sort in
        order); each set's member column is a list of references to its ``anvil<N>_qc`` rows.
        """
        if batch_size < 1:
            raise ValueError(f"Set batch size must be a positive integer, got {batch_size}.")
        batches = [self.rows[i : i + batch_size] for i in range(0, len(self.rows), batch_size)]
        width = len(str(len(batches)))
        return [
            {
                self.set_id_column: f"{self.set_table_name}_{k:0{width}d}",
                self.set_members_column: {
                    "itemsType": "EntityReference",
                    "items": [
                        {"entityType": self.table_name, "entityName": row[self.id_column]}
                        for row in batch
                    ],
                },
            }
            for k, batch in enumerate(batches, start=1)
        ]

    def set_upsert_payload(self, batch_size: int = DEFAULT_SET_BATCH_SIZE) -> dict:
        """The ``table_data`` argument that upserts the ``anvil<N>_qc_set`` rows."""
        return {
            self.set_table_name: {
                "table_id_column": self.set_id_column,
                "row_data": self.set_rows(batch_size),
            }
        }


def spreadsheet_id(sheet: str) -> str:
    """Accept a spreadsheet id or a full Google Sheets URL and return the id."""
    match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", sheet)
    return match.group(1) if match else sheet.strip()


def _normalize(header: str) -> str:
    return header.strip().strip('"').strip().lower()


def _find_column(headers: list[str], wanted: str) -> int:
    """Index of the header matching ``wanted`` (exactly, else on the text before any ``(note)``)."""
    target = _normalize(wanted)
    normalized = [_normalize(h) for h in headers]
    if target in normalized:
        return normalized.index(target)
    for i, header in enumerate(normalized):
        if header.split("(", 1)[0].strip() == target:
            return i
    raise ReleaseSheetError(
        f"Column {wanted!r} not found in the sheet's header row (row {HEADER_ROW}). "
        f"Headers found: {[h for h in headers if h.strip()]}"
    )


def build_release_table(values: list[list[str]], release: int) -> ReleaseTable:
    """Build release ``release``'s table from the worksheet's cell values (``Worksheet.get_all_values()``).

    Selects the rows whose ``Anvil<release>`` cell is ``1`` and keeps only the QC columns. Raises
    ``ReleaseSheetError`` if the layout is unexpected, a selected row has no snapshot UUID, or a snapshot
    UUID appears twice -- a release must never be silently loaded with a dataset missing.
    """
    if release < 1:
        raise ReleaseSheetError(f"Release must be a positive integer, got {release}.")
    if len(values) < HEADER_ROW:
        raise ReleaseSheetError(f"The worksheet has fewer than {HEADER_ROW} rows; no header row.")
    headers = values[HEADER_ROW - 1]
    release_col = _find_column(headers, f"Anvil{release}")
    source_cols = {out: _find_column(headers, header) for out, header in SHEET_COLUMNS.items()}

    table = ReleaseTable(release=release, rows=[])
    catalog = f"anvil{release}"
    problems: list[str] = []
    seen: dict[str, int] = {}
    for row_number, row in enumerate(values[HEADER_ROW:], start=HEADER_ROW + 1):

        def cell(col: int, row=row) -> str:
            return row[col].strip() if col < len(row) else ""

        if cell(release_col) != "1":
            continue
        record = {out: cell(col) for out, col in source_cols.items()}
        snapshot_id = record["snapshot_id"]
        if not snapshot_id:
            problems.append(
                f"row {row_number} ({record['snapshot_name'] or 'no name'}) has no Snapshot UUID"
            )
            continue
        if snapshot_id in seen:
            problems.append(
                f"row {row_number} repeats Snapshot UUID {snapshot_id} (first on row {seen[snapshot_id]})"
            )
            continue
        seen[snapshot_id] = row_number
        table.rows.append({table.id_column: snapshot_id, "catalog": catalog, **record})

    if problems:
        raise ReleaseSheetError(
            f"Cannot load release {release} (column Anvil{release}): "
            + "; ".join(problems)
            + ". Fix the sheet and rerun."
        )
    if not table.rows:
        raise ReleaseSheetError(f"No rows have Anvil{release} set to 1; nothing to load.")
    return table


def read_sheets_service_account(secret: str, credentials=None) -> dict:
    """Read a service account key (JSON) from Secret Manager. ``credentials`` (default: ADC) must be
    allowed to access the secret. The key itself is never logged."""
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient(credentials=credentials)
    payload = client.access_secret_version(name=secret).payload.data.decode("utf-8")
    info = json.loads(payload)
    logger.info("Reading the sheet as %s (key from %s)", info.get("client_email"), secret)
    return info


def read_worksheet_values(
    sheet: str, worksheet: str, service_account_info: Optional[dict] = None
) -> list[list[str]]:
    """Read every cell of the worksheet as text, via pyops ``GoogleSheets``: as the given service
    account, else as the ambient ADC (which needs the Sheets scope)."""
    from ops_utils.google_sheets_util import GoogleSheets  # only this command needs gspread

    sheets = GoogleSheets(service_account_info=service_account_info)
    ws = sheets.gc.open_by_key(spreadsheet_id(sheet)).worksheet(worksheet)
    # get_all_values, not GoogleSheets.get_worksheet_as_dict: the headers are in row 2, not row 1, and
    # get_all_records rejects the sheet's blank/duplicate header cells.
    return ws.get_all_values()


def load_release_table(
    release: int,
    *,
    sheet: str = DEFAULT_SPREADSHEET_ID,
    worksheet: str = DEFAULT_WORKSHEET,
    workspace=None,
    dry_run: bool = False,
    sheets_sa_secret: Optional[str] = DEFAULT_SHEETS_SA_SECRET,
    secret_credentials=None,
    values: Optional[list[list[str]]] = None,
    set_batch_size: int = DEFAULT_SET_BATCH_SIZE,
    measure_size: Optional[Callable[[str], SnapshotSize]] = None,
) -> ReleaseTable:
    """Read release ``release`` from the sheet and (unless ``dry_run``) upsert it into ``workspace``
    (a pyops ``TerraWorkspace``): table ``anvil<N>_qc``, then its sets of at most ``set_batch_size``
    snapshots in ``anvil<N>_qc_set``. The sheet is read as the service account whose key is in
    ``sheets_sa_secret`` (accessed with ``secret_credentials``), or as the ambient ADC when it is empty.
    ``measure_size`` (``--with-sizes``) adds each snapshot's size to its row (see ``add_snapshot_sizes``).
    ``values`` skips the sheet read (tests)."""
    if set_batch_size < 1:
        raise ValueError(f"Set batch size must be a positive integer, got {set_batch_size}.")
    if values is None:
        sa_info = (
            read_sheets_service_account(sheets_sa_secret, secret_credentials)
            if sheets_sa_secret
            else None
        )
        logger.info("Reading worksheet %r of spreadsheet %s", worksheet, spreadsheet_id(sheet))
        values = read_worksheet_values(sheet, worksheet, sa_info)
    table = build_release_table(values, release)
    logger.info("Release %d: %d snapshot(s) marked in anvil%d.", release, len(table.rows), release)
    if measure_size is not None:
        logger.info("Measuring %d snapshot(s) in TDR + BigQuery...", len(table.rows))
        add_snapshot_sizes(table, measure_size)
    set_payload = table.set_upsert_payload(set_batch_size)
    set_count = len(set_payload[table.set_table_name]["row_data"])
    logger.info(
        "Release %d: %d set(s) of at most %d snapshot(s) for table %r.",
        release,
        set_count,
        set_batch_size,
        table.set_table_name,
    )

    if dry_run:
        logger.info(
            "Dry run: not uploading tables %r and %r.", table.table_name, table.set_table_name
        )
        return table
    if workspace is None:
        raise ValueError("workspace is required unless dry_run=True")
    logger.info(
        "Upserting %d row(s) into table %r of workspace %s/%s",
        len(table.rows),
        table.table_name,
        workspace.billing_project,
        workspace.workspace_name,
    )
    workspace.upload_metadata_with_batch_upsert(table.upsert_payload())
    logger.info(
        "Release table uploaded: %s/%s table %s",
        workspace.billing_project,
        workspace.workspace_name,
        table.table_name,
    )
    # A separate upsert, after the members exist: each set references anvil<N>_qc rows.
    logger.info("Upserting %d set(s) into table %r", set_count, table.set_table_name)
    workspace.upload_metadata_with_batch_upsert(set_payload)
    logger.info(
        "Release sets uploaded: %s/%s table %s",
        workspace.billing_project,
        workspace.workspace_name,
        table.set_table_name,
    )
    return table
