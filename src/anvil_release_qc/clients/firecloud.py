"""Firecloud Orchestration import job (via the toolkit's ``TerraWorkspace``).

Step 5 of the flow: import the PFB / TDR export into the workspace and poll the async job to
completion. See docs/export_import_flow.md section 5.

  POST /api/workspaces/<ns>/<name>/importJob   {"url": <signed URL>, "filetype": "pfb", "options": null}  -> 202
  GET  /api/workspaces/<ns>/<name>/importJob/<jobId>  (poll) -> terminal status

Confirmed against a real dev import (2026-06-11): submit returns ``{"jobId", "url"}``; the status
endpoint returns ``{"filetype", "jobId", "status"}`` (see the status constants below). The HTTP calls
are the toolkit's ``TerraWorkspace.import_job`` / ``get_import_job_status``, run through
``clients.toolkit.GuardedRunRequest`` (redacted logging, timeout, no retries).
"""

from __future__ import annotations

import logging
import time
from typing import Optional

from ops_utils.terra_util import TerraWorkspace

from anvil_release_qc.logging_setup import LOGGER_NAME
from anvil_release_qc.safety import SignedUrl

logger = logging.getLogger(LOGGER_NAME)

JOB_ID_FIELDS = ("jobId", "id")  # the submit response uses "jobId"
SUCCESS_STATUS = "Done"
FAILURE_STATUSES = frozenset({"Error"})
# In-progress statuses keep polling: Pending, Translating, ReadyForUpsert, Upserting (+ any unknown).


def submit_import_job(
    workspace: TerraWorkspace,
    signed_url: SignedUrl,
    *,
    filetype: str = "pfb",
    options: Optional[dict] = None,
) -> dict:
    """Start the import of ``signed_url`` into ``workspace``; return the submit response."""
    # THE SINGLE SITE that unwraps the signed URL: it goes straight into the importJob body and
    # nowhere else. The destination/provenance checks (safety.verify_pfb_handoff) run before this,
    # and the request body is logged redacted (GuardedRunRequest). Do not add other reveal() calls.
    # filetype/options vary by flow: ade-qc -> ("pfb", None); tdr-qc -> ("tdrexport",
    # {"tdrSyncPermissions": ...}). The import endpoint and polling are identical for both.
    return workspace.import_job(signed_url.reveal(), filetype, options).json()


def wait_for_import(
    workspace: TerraWorkspace,
    job_id: str,
    poll_interval: float = 30.0,
    max_wait: float = 7200.0,
) -> dict:
    """Poll until the import job succeeds ('Done'); raise on failure ('Error') or timeout.

    PFB imports can run a long time (~1 hour, sometimes more), hence the generous ``max_wait``.
    Any non-terminal status (Pending/Translating/ReadyForUpsert/Upserting/unknown) keeps polling.
    """
    deadline = time.monotonic() + max_wait
    while True:
        job = workspace.get_import_job_status(job_id).json()
        status = job.get("status")
        logger.info("Import job %s: status=%s", job_id, status)
        if status == SUCCESS_STATUS:
            return job
        if status in FAILURE_STATUSES:
            # Backstop for an empty/incomplete import source. For ade-qc this most often means Azul was
            # (re)indexing when the manifest was generated (its manifest API returns 200 with an empty
            # manifest); the ade-qc reindexing preflight normally catches this first, but a reindex can
            # begin in the small window after that check. See azul_auth.assert_azul_not_reindexing.
            hint = ""
            if "not found, or file was empty" in str(job):
                hint = (
                    " -- the imported manifest was empty/incomplete; for ade-qc this commonly means "
                    "Azul was (re)indexing when the manifest was generated (check Azul /health/progress "
                    "and re-run after indexing completes)"
                )
            raise RuntimeError(f"Import job {job_id} failed with status '{status}': {job}{hint}")
        if time.monotonic() > deadline:
            raise TimeoutError(f"Import job {job_id} did not finish within {max_wait}s.")
        time.sleep(poll_interval)


def import_job_id(submit_response: dict) -> str:
    """Extract the import job id from the submit response."""
    for field in JOB_ID_FIELDS:
        if submit_response.get(field):
            return submit_response[field]
    raise ValueError(f"Could not find an import job id in the submit response: {submit_response}")
