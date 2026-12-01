"""Workspace create/delete timing probe (POD-3437: Terra workspace-creation limits).

Creates one empty Terra workspace, times the create, deletes it, times the delete. Used by
``wdl/workspace_create_delete_test.wdl``, which scatters it N-wide to see how workspace creation behaves
under concurrent load. Deliberately uses a plain ``create_workspace`` (no adopt-on-timeout retry like the
QC pipeline's ``_create_workspace_resilient``) so the measured time is the real create latency.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

import requests
from ops_utils.terra_util import TerraWorkspace

from anvil_release_qc.clients.toolkit import make_terra_workspace
from anvil_release_qc.config import ResolvedTier
from anvil_release_qc.logging_setup import LOGGER_NAME

logger = logging.getLogger(LOGGER_NAME)

NAME_PREFIX = "Test_Workspace_"
CREATE_TIMEOUT = 600  # seconds; generous, since slow creation is exactly what is being measured


def limits_workspace_name(index: int, total: int) -> str:
    """``Test_Workspace_01`` ... for 1-based ``index``; zero-padded to at least 2 digits (wider if ``total`` needs it)."""
    if not 1 <= index <= total:
        raise ValueError(f"index {index} must be between 1 and total {total}")
    return f"{NAME_PREFIX}{index:0{max(2, len(str(total)))}d}"


@dataclass
class CreateDeleteResult:
    workspace_name: str
    create_seconds: float
    delete_seconds: Optional[float]  # None if the delete did not happen / failed
    created: bool
    deleted: bool
    error: str = ""


def run_create_delete(workspace: TerraWorkspace) -> CreateDeleteResult:
    """Create then delete ``workspace``, timing each. Never raises for API errors: they are recorded in
    the result (a failed create skips the delete; a failed delete leaves the workspace in place)."""
    ref = f"{workspace.billing_project}/{workspace.workspace_name}"
    result = CreateDeleteResult(workspace.workspace_name, 0.0, None, False, False)

    start = time.monotonic()
    try:
        workspace.create_workspace(
            attributes={"description": "Workspace-creation limits test; deleted immediately."},
            enhanced_bucket_logging=True,
            direct_to_rawls=True,
        )
    except requests.exceptions.RequestException as exc:
        result.create_seconds = time.monotonic() - start
        result.error = f"create failed: {exc}"
        logger.error("Creating %s failed after %.1fs: %s", ref, result.create_seconds, exc)
        return result
    result.create_seconds = time.monotonic() - start
    result.created = True
    logger.info("Created %s in %.1fs", ref, result.create_seconds)

    start = time.monotonic()
    try:
        workspace.delete_workspace()
    except requests.exceptions.RequestException as exc:
        result.delete_seconds = time.monotonic() - start
        result.error = f"delete failed: {exc}"
        logger.error("Deleting %s failed after %.1fs: %s (left in place)", ref, result.delete_seconds, exc)
        return result
    result.delete_seconds = time.monotonic() - start
    result.deleted = True
    logger.info("Deleted %s in %.1fs", ref, result.delete_seconds)
    return result


def upsert_result_row(
    results_workspace: TerraWorkspace, table_name: str, result: CreateDeleteResult
) -> None:
    """Upsert ``result`` as ONE row of ``table_name`` in ``results_workspace`` (row id = workspace name)."""
    id_column = f"{table_name}_id"
    row = {
        id_column: result.workspace_name,
        "create_seconds": round(result.create_seconds, 1),
        # -1 = the delete never happened (create failed) or failed.
        "delete_seconds": -1 if result.delete_seconds is None else round(result.delete_seconds, 1),
        "created": result.created,
        "deleted": result.deleted,
        "error": result.error,
    }
    results_workspace.upload_metadata_with_batch_upsert(
        {table_name: {"table_id_column": id_column, "row_data": [row]}}
    )
    logger.info(
        "Wrote row %s to table %s in %s/%s",
        result.workspace_name,
        table_name,
        results_workspace.billing_project,
        results_workspace.workspace_name,
    )


def run_workspace_create_delete(
    tier: ResolvedTier,
    token_provider: Callable[[], str],
    workspace_name: str,
    billing_project: str,
    result_file: Optional[Path] = None,
    results_workspace: Optional[tuple[str, str]] = None,
    table_name: Optional[str] = None,
) -> CreateDeleteResult:
    """Create + delete ``workspace_name`` under ``billing_project``, then (if ``table_name`` is given)
    upsert one row into that table of ``results_workspace`` (namespace, name); optionally write the
    result JSON. The row is written even when the create/delete failed."""
    workspace = make_terra_workspace(
        tier=tier, token_provider=token_provider, namespace=billing_project, name=workspace_name, timeout=CREATE_TIMEOUT
    )
    result = run_create_delete(workspace)
    if table_name:
        if results_workspace is None:
            raise ValueError("results_workspace is required with table_name")
        upsert_result_row(
            make_terra_workspace(tier, token_provider, *results_workspace), table_name, result
        )
    if result_file is not None:
        result_file.write_text(json.dumps(asdict(result)))
    return result
