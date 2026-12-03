"""load-release-table: sheet parsing, the upsert payload, and the CLI wiring (no network)."""

import logging

import pytest
import requests
from google.api_core import exceptions as gexc
from typer.testing import CliRunner

from anvil_release_qc import cli
from anvil_release_qc.bigquery import BigQueryAccessError
from anvil_release_qc.release_table import (
    NOT_AVAILABLE,
    ReleaseSheetError,
    SnapshotSize,
    build_release_table,
    load_release_table,
    measure_snapshot_size,
    spreadsheet_id,
)

HEADERS = [
    "Snapshot Name (duplicate, invalid name)",
    "Dataset Name",
    "Dataset ID",
    "Snapshot UUID",
    "Google Project ID",
    "Created",
    "Retracted",
    "Schema Version",
    '"Broad\'s Comment (not necessarily complete)"',
    "Active Count",
    "Overridden?",
    "Overrides?",
    "First Release",
    "Public",
    '"UCSC\'s Comment (unreliable, deprecated as of 8/5/26)"',
    "Link to conversation or ticket",
    "Anvil1",
    "Anvil15",
    "Anvil16",
]


def _row(name, uuid, schema="v2", first="anvil5", public="1", anvil1="", anvil15="", anvil16=""):
    values = dict.fromkeys(HEADERS, "")
    values.update(
        {
            HEADERS[0]: name,
            "Snapshot UUID": uuid,
            "Schema Version": schema,
            "First Release": first,
            "Public": public,
            "Anvil1": anvil1,
            "Anvil15": anvil15,
            "Anvil16": anvil16,
        }
    )
    return [values[h] for h in HEADERS]


def _sheet(*rows):
    return [["AnVIL release tracking"], HEADERS, *rows]


SHEET = _sheet(
    _row("ANVIL_a", "uuid-a", anvil15="1", anvil16="1"),
    _row("ANVIL_b", "uuid-b", public="0", anvil16="1"),
    _row("ANVIL_c", "uuid-c", anvil15="1"),
    _row("ANVIL_d", "uuid-d", anvil16="0"),
)


def test_selects_rows_marked_1_and_maps_columns():
    table = build_release_table(SHEET, 16)
    assert table.table_name == "anvil16_qc"
    assert table.id_column == "anvil16_qc_id"
    assert table.rows == [
        {
            "anvil16_qc_id": "uuid-a",
            "catalog": "anvil16",
            "snapshot_id": "uuid-a",
            "snapshot_name": "ANVIL_a",
            "first_release": "anvil5",
            "public": "1",
            "schema_version": "v2",
        },
        {
            "anvil16_qc_id": "uuid-b",
            "catalog": "anvil16",
            "snapshot_id": "uuid-b",
            "snapshot_name": "ANVIL_b",
            "first_release": "anvil5",
            "public": "0",
            "schema_version": "v2",
        },
    ]


def test_upsert_payload_uses_table_id_column():
    table = build_release_table(SHEET, 15)
    payload = table.upsert_payload()
    assert list(payload) == ["anvil15_qc"]
    assert payload["anvil15_qc"]["table_id_column"] == "anvil15_qc_id"
    assert [r["snapshot_id"] for r in payload["anvil15_qc"]["row_data"]] == ["uuid-a", "uuid-c"]


def _many(n):
    return build_release_table(
        _sheet(*[_row(f"ANVIL_{i}", f"uuid-{i}", anvil16="1") for i in range(n)]), 16
    )


def _members(set_row):
    return [item["entityName"] for item in set_row["anvil16_qcs"]["items"]]


def test_sets_default_to_batches_of_150():
    table = _many(320)
    payload = table.set_upsert_payload()
    assert list(payload) == ["anvil16_qc_set"]
    assert payload["anvil16_qc_set"]["table_id_column"] == "anvil16_qc_set_id"
    sets = payload["anvil16_qc_set"]["row_data"]
    assert [s["anvil16_qc_set_id"] for s in sets] == [
        "anvil16_qc_set_1",
        "anvil16_qc_set_2",
        "anvil16_qc_set_3",
    ]
    assert [len(_members(s)) for s in sets] == [150, 150, 20]
    # Every snapshot is in exactly one set, in sheet order.
    assert [m for s in sets for m in _members(s)] == [f"uuid-{i}" for i in range(320)]
    assert sets[0]["anvil16_qcs"]["itemsType"] == "EntityReference"
    assert sets[0]["anvil16_qcs"]["items"][0] == {
        "entityType": "anvil16_qc",
        "entityName": "uuid-0",
    }


def test_set_batch_size_is_configurable_and_ids_sort_in_order():
    sets = _many(25).set_rows(batch_size=2)
    assert len(sets) == 13
    assert sets[0]["anvil16_qc_set_id"] == "anvil16_qc_set_01"
    assert sets[-1]["anvil16_qc_set_id"] == "anvil16_qc_set_13"
    assert _members(sets[-1]) == ["uuid-24"]


def test_one_set_when_batch_covers_release():
    sets = build_release_table(SHEET, 16).set_rows()
    assert sets == [
        {
            "anvil16_qc_set_id": "anvil16_qc_set_1",
            "anvil16_qcs": {
                "itemsType": "EntityReference",
                "items": [
                    {"entityType": "anvil16_qc", "entityName": "uuid-a"},
                    {"entityType": "anvil16_qc", "entityName": "uuid-b"},
                ],
            },
        }
    ]


@pytest.mark.parametrize("size", [0, -1])
def test_set_batch_size_must_be_positive(size):
    with pytest.raises(ValueError, match="positive"):
        build_release_table(SHEET, 16).set_rows(size)
    with pytest.raises(ValueError, match="positive"):
        load_release_table(16, values=SHEET, dry_run=True, set_batch_size=size)


def test_short_rows_are_padded():
    # The Sheets API drops trailing empty cells, so a row can be shorter than the header.
    short = _row("ANVIL_e", "uuid-e", anvil16="1")
    table = build_release_table(_sheet(short, _row("ANVIL_f", "uuid-f")[:5]), 16)
    assert [r["snapshot_id"] for r in table.rows] == ["uuid-e"]


def test_unknown_release_column_fails():
    with pytest.raises(ReleaseSheetError, match="Anvil17"):
        build_release_table(SHEET, 17)


def test_release_with_no_rows_fails():
    with pytest.raises(ReleaseSheetError, match="No rows have Anvil1 set to 1"):
        build_release_table(SHEET, 1)


def test_missing_uuid_fails():
    sheet = _sheet(_row("ANVIL_a", "uuid-a", anvil16="1"), _row("ANVIL_x", "", anvil16="1"))
    with pytest.raises(ReleaseSheetError, match="row 4 .*no Snapshot UUID"):
        build_release_table(sheet, 16)


def test_duplicate_uuid_fails():
    sheet = _sheet(_row("ANVIL_a", "uuid-a", anvil16="1"), _row("ANVIL_a2", "uuid-a", anvil16="1"))
    with pytest.raises(ReleaseSheetError, match="repeats Snapshot UUID uuid-a"):
        build_release_table(sheet, 16)


def test_missing_qc_column_fails():
    sheet = [[], [h for h in HEADERS if h != "Public"]]
    with pytest.raises(ReleaseSheetError, match="'Public' not found"):
        build_release_table(sheet, 16)


def test_spreadsheet_id_accepts_url_or_id():
    url = "https://docs.google.com/spreadsheets/d/1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs/edit?gid=1#gid=1"
    assert spreadsheet_id(url) == "1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs"
    assert spreadsheet_id(" abc123 ") == "abc123"


class _FakeWorkspace:
    billing_project = "anvil-developer-work"
    workspace_name = "anvil_release_qc"

    def __init__(self):
        self.uploads = []

    def upload_metadata_with_batch_upsert(self, table_data, force=False):
        self.uploads.append((table_data, force))


def test_load_uploads_table_then_sets():
    ws = _FakeWorkspace()
    table = load_release_table(16, workspace=ws, values=SHEET)
    assert ws.uploads == [(table.upsert_payload(), False), (table.set_upsert_payload(), False)]


def test_load_passes_set_batch_size():
    ws = _FakeWorkspace()
    table = load_release_table(16, workspace=ws, values=SHEET, set_batch_size=1)
    sets = ws.uploads[1][0]["anvil16_qc_set"]["row_data"]
    assert [s["anvil16_qc_set_id"] for s in sets] == ["anvil16_qc_set_1", "anvil16_qc_set_2"]
    assert ws.uploads[1][0] == table.set_upsert_payload(1)


def test_dry_run_uploads_nothing():
    ws = _FakeWorkspace()
    load_release_table(16, workspace=ws, values=SHEET, dry_run=True)
    assert ws.uploads == []


@pytest.fixture
def no_log_setup(monkeypatch):
    """Keep the CLI from reconfiguring the shared package logger (other tests rely on caplog)."""
    monkeypatch.setattr(cli, "setup_simple_logging", lambda: logging.getLogger("test"))
    monkeypatch.setattr(cli, "log_run_start", lambda *a, **k: None)
    monkeypatch.setattr(cli, "credentials_for_tier", lambda tier: "CREDS")
    monkeypatch.setattr(cli, "resolve_tier_identity", lambda creds, tier: "me@example.org")


def test_cli_dry_run_defaults(monkeypatch, no_log_setup):
    seen = {}

    def fake_load(release, **kwargs):
        seen.update(release=release, **kwargs)

    monkeypatch.setattr(cli, "load_release_table", fake_load)
    result = CliRunner().invoke(cli.app, ["load-release-table", "--release", "16", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert seen == {
        "release": 16,
        "sheet": "1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs",
        "worksheet": "AnVIL Prod",
        "workspace": None,
        "dry_run": True,
        "sheets_sa_secret": "projects/ops-team-metrics/secrets/sheets_sa/versions/latest",
        "secret_credentials": "CREDS",
        "set_batch_size": 150,
        "measure_size": None,  # sizes are opt-in (--with-sizes)
    }


def test_cli_set_batch_size(monkeypatch, no_log_setup):
    seen = {}
    monkeypatch.setattr(cli, "load_release_table", lambda release, **kw: seen.update(kw))
    result = CliRunner().invoke(
        cli.app, ["load-release-table", "-r", "16", "--dry-run", "--set-batch-size", "50"]
    )
    assert result.exit_code == 0, result.output
    assert seen["set_batch_size"] == 50


def test_cli_rejects_non_positive_set_batch_size(monkeypatch, no_log_setup):
    monkeypatch.setattr(cli, "load_release_table", lambda release, **kw: None)
    result = CliRunner().invoke(
        cli.app, ["load-release-table", "-r", "16", "--dry-run", "--set-batch-size", "0"]
    )
    assert result.exit_code == 2


def test_cli_sheet_error_exits_1(monkeypatch, no_log_setup, caplog):

    def boom(release, **kwargs):
        raise ReleaseSheetError("No rows have Anvil99 set to 1; nothing to load.")

    monkeypatch.setattr(cli, "load_release_table", boom)
    result = CliRunner().invoke(cli.app, ["load-release-table", "-r", "99", "--dry-run"])
    assert result.exit_code == 1
    assert "Anvil99" in caplog.text


def test_sheet_read_uses_service_account_from_secret(monkeypatch):
    import sys
    import types

    from anvil_release_qc import release_table

    calls = {}

    class FakeSecretClient:
        def __init__(self, credentials=None):
            calls["secret_credentials"] = credentials

        def access_secret_version(self, name):
            calls["secret"] = name
            data = (
                b'{"type": "service_account", "client_email": "sa@example.iam.gserviceaccount.com"}'
            )
            return types.SimpleNamespace(payload=types.SimpleNamespace(data=data))

    secretmanager = types.SimpleNamespace(SecretManagerServiceClient=FakeSecretClient)
    monkeypatch.setitem(sys.modules, "google.cloud.secretmanager", secretmanager)
    monkeypatch.setattr("google.cloud.secretmanager", secretmanager, raising=False)

    def fake_read(sheet, worksheet, service_account_info=None):
        calls["sa_info"] = service_account_info
        return SHEET

    monkeypatch.setattr(release_table, "read_worksheet_values", fake_read)
    table = load_release_table(
        16, dry_run=True, sheets_sa_secret="projects/p/secrets/s/versions/1", secret_credentials="C"
    )
    assert len(table.rows) == 2
    assert calls["secret"] == "projects/p/secrets/s/versions/1"
    assert calls["secret_credentials"] == "C"
    assert calls["sa_info"]["client_email"] == "sa@example.iam.gserviceaccount.com"


def test_empty_secret_reads_with_adc(monkeypatch):
    from anvil_release_qc import release_table

    seen = {}

    def fake_read(sheet, worksheet, service_account_info=None):
        seen["sa_info"] = service_account_info
        return SHEET

    monkeypatch.setattr(release_table, "read_worksheet_values", fake_read)
    load_release_table(16, dry_run=True, sheets_sa_secret="")
    assert seen["sa_info"] is None


# --- --with-sizes: snapshot size per row, NA when it can't be read ---


def _http_error(status):
    resp = requests.Response()
    resp.status_code = status
    return requests.exceptions.HTTPError(f"{status} Client Error", response=resp)


def test_sizes_are_added_and_failures_become_na():
    sizes = {"uuid-a": SnapshotSize(5, 1_200, 900)}
    errors = {"uuid-b": _http_error(403)}

    def measure(snapshot_id):
        if snapshot_id in errors:
            raise errors[snapshot_id]
        return sizes[snapshot_id]

    ws = _FakeWorkspace()
    table = load_release_table(16, workspace=ws, values=SHEET, measure_size=measure)
    rows = {row["snapshot_id"]: row for row in ws.uploads[0][0]["anvil16_qc"]["row_data"]}
    assert {
        k: rows["uuid-a"][k]
        for k in ("total_table_count", "total_row_count", "largest_table_rows", "size_note")
    } == {
        "total_table_count": 5,
        "total_row_count": 1_200,
        "largest_table_rows": 900,
        "size_note": "",
    }
    assert {
        k: rows["uuid-b"][k]
        for k in ("total_table_count", "total_row_count", "largest_table_rows", "size_note")
    } == {
        "total_table_count": NOT_AVAILABLE,
        "total_row_count": NOT_AVAILABLE,
        "largest_table_rows": NOT_AVAILABLE,
        "size_note": "no access: TDR returned 403",
    }
    assert len(table.rows) == 2  # a failed size never drops a row or stops the load


def test_size_failures_are_summarized_by_reason(caplog):
    def measure(snapshot_id):
        raise _http_error(403)

    with caplog.at_level(logging.WARNING, logger="anvil_release_qc"):
        load_release_table(16, values=SHEET, dry_run=True, measure_size=measure)
    assert "NA reasons: 2 x no access: TDR returned 403" in caplog.text


@pytest.mark.parametrize(
    ("exc", "note"),
    [
        (_http_error(401), "no access: TDR returned 401"),
        (_http_error(404), "not found in TDR (404)"),
        (_http_error(500), "TDR error 500"),
        (gexc.Forbidden("denied"), "no access: BigQuery returned 403"),
        (gexc.NotFound("gone"), "BigQuery dataset not found (404)"),
        (
            ValueError("no BigQuery access information"),
            "error: ValueError: no BigQuery access information",
        ),
    ],
)
def test_size_notes(exc, note):
    def measure(snapshot_id):
        raise exc

    table = load_release_table(16, values=SHEET, dry_run=True, measure_size=measure)
    assert {row["size_note"] for row in table.rows} == {note}


class _Snapshot:
    def json(self):
        return {"accessInformation": {"bigQuery": {"projectId": "proj", "datasetName": "ds"}}}


class _Tdr:
    def get_snapshot_info(self, snapshot_id, info_to_include=None):
        assert info_to_include == ["ACCESS_INFORMATION"]
        return _Snapshot()


class _Row:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Job:
    def __init__(self, rows):
        self._rows = rows

    def result(self):
        return self._rows


class _BqClient:
    def __init__(self, tables):
        self.tables = tables  # {table: (n_cols, n_rows)}

    def query(self, sql):
        if "INFORMATION_SCHEMA" in sql:
            return _Job([_Row(table_name=t, n_cols=c) for t, (c, _) in self.tables.items()])
        assert "datarepo_row_ids" not in sql  # system table is never counted
        return _Job([_Row(t=t, n=n) for t, (_, n) in self.tables.items() if t in sql])


def test_measure_snapshot_size_matches_the_runs_data_volume():
    client = _BqClient(
        {
            "anvil_donor": (10, 4_000),
            "submitter_labs": (40, 600_000),  # over the 350k import limit
            "file_inventory": (12, 900_000),  # never imported: not the "largest table"
            "datarepo_row_ids": (1, 9_999_999),  # system table: excluded
            "empty_table": (6, 0),  # empty: not counted
        }
    )
    size = measure_snapshot_size(_Tdr(), client, "uuid-a")
    assert size == SnapshotSize(
        total_table_count=3, total_row_count=1_504_000, largest_table_rows=600_000
    )


def test_cli_with_sizes_builds_a_measure(monkeypatch, no_log_setup):
    seen = {}
    monkeypatch.setattr(cli, "load_release_table", lambda release, **kw: seen.update(kw))
    monkeypatch.setattr(
        cli, "check_bigquery_access", lambda creds, project: seen.update(bq=project)
    )
    monkeypatch.setattr(cli, "make_tdr", lambda tier, token: "TDR")
    monkeypatch.setattr(cli.bigquery, "Client", lambda project, credentials: "BQ")
    monkeypatch.setattr(
        cli,
        "measure_snapshot_size",
        lambda tdr, bq, sid: SnapshotSize(1, 2, 2) if (tdr, bq) == ("TDR", "BQ") else None,
    )
    result = CliRunner().invoke(
        cli.app, ["load-release-table", "-r", "16", "--dry-run", "--with-sizes"]
    )
    assert result.exit_code == 0, result.output
    assert seen["bq"] == "terra-ec38e08d"  # prod default billing project
    assert seen["measure_size"]("uuid-a") == SnapshotSize(1, 2, 2)


def test_cli_with_sizes_fails_fast_on_bigquery_access(monkeypatch, no_log_setup):
    monkeypatch.setattr(cli, "load_release_table", lambda release, **kw: None)

    def no_access(creds, project):
        raise BigQueryAccessError("cannot run jobs in terra-ec38e08d")

    monkeypatch.setattr(cli, "check_bigquery_access", no_access)
    result = CliRunner().invoke(
        cli.app, ["load-release-table", "-r", "16", "--dry-run", "--with-sizes"]
    )
    assert result.exit_code == 2
