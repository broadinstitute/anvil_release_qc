"""Tabular data sources for QC comparison.

A `TabularDataSource` reports a uniform per-table inventory -- row count and column counts -- so the
engine can compare the TDR snapshot (BigQuery) against the Analysis Workspace (Rawls) without knowing
where the data lives. The inventory carries what T1-T2 need; richer population (ids, cell values for
T3-T4) extends this seam additively.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from google.cloud import bigquery
from ops_utils.terra_util import TerraWorkspace

from anvil_release_qc.bigquery import table_row_counts
from anvil_release_qc.compare.profile import ComparisonProfile


@dataclass(frozen=True)
class TableShape:
    """Per-table shape: row count, total columns, and non-empty columns.

    On the AW (Rawls) side every attribute present is non-empty (Terra drops empty source columns on
    import), so ``nonempty_columns == total_columns`` there. On the TDR snapshot (BigQuery) side,
    ``nonempty_columns`` excludes all-null / all-empty-array columns -- the baseline the import keeps --
    and is ``None`` for a table the comparison does not compare (its columns are not measured).
    """

    row_count: int
    total_columns: int
    nonempty_columns: Optional[int]


class TabularDataSource(ABC):
    """A source of tabular data that can report its per-table inventory."""

    label: str

    @abstractmethod
    def table_inventory(self) -> dict[str, TableShape]:
        """Return ``{table_name: TableShape}`` for every table this source exposes."""
        raise NotImplementedError


# --- TDR snapshot (BigQuery) ---


def build_nonempty_query(
    project: str, dataset: str, table: str, columns: list[tuple[str, str]]
) -> str:
    """SQL returning the row count and, per column, the count of non-empty values.

    Columns are aliased positionally (``c0``, ``c1`` ...) so the query is collision-free regardless of
    column name. A value counts as non-empty when an array is non-empty (``ARRAY_LENGTH > 0``) or a
    scalar ``IS NOT NULL``.
    """
    parts = ["COUNT(*) AS row_count"]
    for i, (name, dtype) in enumerate(columns):
        col = f"`{name}`"
        cond = (
            f"ARRAY_LENGTH({col}) > 0"
            if dtype.upper().startswith("ARRAY")
            else f"{col} IS NOT NULL"
        )
        parts.append(f"COUNTIF({cond}) AS c{i}")
    return f"SELECT {', '.join(parts)} FROM `{project}.{dataset}.{table}`"


class BigQuerySnapshotSource(TabularDataSource):
    """Reads the TDR snapshot's tables from BigQuery (the reference / source of truth).

    Row counts come from one cheap ``COUNT(*)`` query. The costly per-column non-empty scan (it reads
    every value of every column) runs only for tables ``profile`` compares -- not for excluded, empty,
    or over-the-import-limit tables, which are the largest and are discarded by the engine anyway. The
    scans are submitted together and run concurrently in BigQuery.
    """

    def __init__(
        self,
        client: bigquery.Client,
        project: str,
        dataset: str,
        profile: Optional[ComparisonProfile] = None,
    ) -> None:
        self.client = client
        self.project = project
        self.dataset = dataset
        self.profile = profile or ComparisonProfile()
        self.label = f"TDR snapshot BigQuery {project}.{dataset}"

    def _columns(self) -> dict[str, list[tuple[str, str]]]:
        query = (
            f"SELECT table_name, column_name, data_type "
            f"FROM `{self.project}.{self.dataset}`.INFORMATION_SCHEMA.COLUMNS "
            f"ORDER BY table_name, ordinal_position"
        )
        out: dict[str, list[tuple[str, str]]] = {}
        for row in self.client.query(query).result():
            out.setdefault(row.table_name, []).append((row.column_name, row.data_type))
        return out

    def table_inventory(self) -> dict[str, TableShape]:
        columns = self._columns()
        rows = table_row_counts(self.client, self.project, self.dataset, columns)
        # Submit every scan first (client.query starts the job and returns), then collect the results.
        scans = {
            table: self.client.query(build_nonempty_query(self.project, self.dataset, table, cols))
            for table, cols in columns.items()
            if self.profile.compares_reference_table(table, rows.get(table, 0))
        }
        inventory: dict[str, TableShape] = {}
        for table, cols in columns.items():
            nonempty: Optional[int] = None
            if table in scans:
                row = next(iter(scans[table].result()))
                nonempty = sum(1 for i in range(len(cols)) if (row[f"c{i}"] or 0) > 0)
            inventory[table] = TableShape(
                row_count=rows.get(table, 0), total_columns=len(cols), nonempty_columns=nonempty
            )
        return inventory


# --- Analysis Workspace (Rawls) ---


def parse_entity_metadata(metadata: dict) -> dict[str, TableShape]:
    """Convert Rawls ``GET .../entities`` metadata into ``{entity_type: TableShape}``."""
    inventory: dict[str, TableShape] = {}
    for entity_type, meta in metadata.items():
        attrs = len(meta.get("attributeNames", []))
        inventory[entity_type] = TableShape(
            row_count=meta.get("count", 0), total_columns=attrs, nonempty_columns=attrs
        )
    return inventory


class RawlsWorkspaceSource(TabularDataSource):
    """Reads an Analysis Workspace's data tables from Rawls (the *candidate* in release QC)."""

    def __init__(self, workspace: TerraWorkspace) -> None:
        self.workspace = workspace
        self.label = f"AW {workspace.billing_project}/{workspace.workspace_name}"

    def table_inventory(self) -> dict[str, TableShape]:
        # use_cache=False: right after an import the cached entity counts can be stale, and QC compares
        # exact row counts.
        return parse_entity_metadata(self.workspace.get_workspace_entity_info(use_cache=False).json())
