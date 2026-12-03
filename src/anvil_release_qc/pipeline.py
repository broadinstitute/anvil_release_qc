"""End-to-end QC pipeline orchestration.

Two export/import flows share the same QC tail; each differs only in how it produces the contained
signed URL handed to the Terra import:

- **ade-qc** (docs/export_import_flow.md): TDR retrieveSnapshot -> BigQuery anvil_dataset.dataset_id
  -> Azul manifest (verbatim.pfb, poll) -> [shared tail].
- **tdr-qc** (docs/tdr_export_flow.md): TDR retrieveSnapshot -> TDR snapshot export (poll) -> signed
  manifest.json -> [shared tail].

The **shared tail** (``_create_import_and_qc``) is: Rawls createWorkspace (authorizationDomain: [])
-> Firecloud importJob -> poll to success -> QC (AW-vs-snapshot table comparison T1-T2 + auth-domain
verification). ade-qc uses Azul + an Azul token; tdr-qc uses Terra/ADC tokens throughout.

End-to-end execution requires real per-tier ADC credentials and a real TDR snapshot, and creates a
real workspace, which is deleted again if the QC reports no validation errors (and retained for
review otherwise).
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

import requests
from google.auth.credentials import Credentials
from ops_utils.terra_util import TerraWorkspace

from anvil_release_qc import __version__
from anvil_release_qc.auth import bearer_token, credentials_for_tier, resolve_tier_identity
from anvil_release_qc.azul_auth import (
    MIN_TOKEN_SECONDS_FOR_RUN,
    AzulReindexingError,
    AzulTokenError,
    assert_azul_not_reindexing,
    expected_client_id,
    azul_token_uri,
    read_azul_token,
    validate_azul_token,
)
from anvil_release_qc.bigquery import (
    check_bigquery_access,
    resolve_dataset_id,
    snapshot_data_volume,
)
from anvil_release_qc.clients.azul import AzulClient
from anvil_release_qc.clients.firecloud import import_job_id, submit_import_job, wait_for_import
from anvil_release_qc.clients.rawls import workspace_auth_domains
from anvil_release_qc.clients.tdr import (
    EXPORT_GS_PATHS,
    SNAPSHOT_INCLUDE,
    VALIDATE_PRIMARY_KEY_UNIQUENESS,
    export_manifest_url,
    snapshot_bigquery_access,
    wait_for_export_job,
)
from anvil_release_qc.clients.toolkit import make_tdr, make_terra_workspace
from anvil_release_qc.compare.profile import TDR_SYSTEM_TABLES
from anvil_release_qc.compare.qc import run_qc_comparison
from anvil_release_qc.config import SERVICE_URLS, ResolvedTier, resolve_settings
from anvil_release_qc.logging_setup import LOGGER_NAME, log_run_start, setup_logging
from anvil_release_qc.safety import (
    SIGNED_URL_ALLOWED_PREFIXES,
    ControlledAccessNotApprovedError,
    SafetyError,
    SignedUrl,
    assert_consent_permitted,
    is_open_access,
    tdr_export_allowed_prefixes,
    verify_pfb_handoff,
)
from anvil_release_qc.timing import log_stage_summary, stage_timer
from anvil_release_qc.workspace import ADE_NAME_INFIX, TDR_NAME_INFIX, workspace_name

logger = logging.getLogger(LOGGER_NAME)

# tdr-qc importJob shape (Terra import of a TDR snapshot export; see docs/tdr_export_flow.md).
TDR_IMPORT_FILETYPE = "tdrexport"
# ``tdrSyncPermissions=False`` for ALL data, incl. controlled-access. Confirmed correct + safe (2026-06-27)
# from a prod CONTROLLED-access capture (the GRU dGTEx flow used False) plus: the import applies the
# snapshot's auth domain to the workspace INDEPENDENTLY of this flag (verified), so False does not
# under-protect; and False is least-privilege -- a new workspace is owner-only and sharing stays gated by
# the auth domain, whereas True would sync the snapshot's reader policies (granting access we don't intend).
# See risk R8 and docs/tdr_export_flow.md.
TDR_SYNC_PERMISSIONS = False

# Rawls createWorkspace provisions a GCS bucket and is the slow call in the tail; run several-wide by
# the batch runner it can be slow enough that either the client read-times-out OR a proxy in front of
# Rawls returns a 5xx (observed: 502 Bad Gateway at ~120s) even while Rawls is healthy and the workspace
# was created server-side. Give the client headroom and -- on a timeout OR a 5xx -- confirm-or-adopt the
# workspace (see _create_workspace_resilient) rather than abandoning an orphaned (import-less) one. R4.
RAWLS_TIMEOUT = 300  # seconds
WORKSPACE_ADOPT_ATTEMPTS = 5  # GETs to confirm the workspace after a failed/uncertain create
WORKSPACE_ADOPT_POLL_SECONDS = 5.0  # between those GETs
WORKSPACE_ADOPT_GET_TIMEOUT = 30  # per-GET timeout, so a slow GET is not governed by RAWLS_TIMEOUT


def _http_status(exc: requests.exceptions.HTTPError) -> Optional[int]:
    """The HTTP status code carried by a requests ``HTTPError``, or ``None`` if unavailable."""
    return getattr(getattr(exc, "response", None), "status_code", None)


def _delete_workspace(workspace: TerraWorkspace) -> None:
    """Delete a QC workspace after a passing QC. A failed delete never changes the QC result.

    Only ever called with the workspace this run created, and only when QC reported no validation errors.
    If the delete fails the workspace is simply left in place (and the failure logged) for manual cleanup.
    """
    ref = f"{workspace.billing_project}/{workspace.workspace_name}"
    try:
        workspace.delete_workspace()
    except requests.exceptions.RequestException as exc:
        logger.warning("QC passed, but deleting workspace %s failed (%s); it was left in place.", ref, exc)
        return
    logger.info("QC passed with no validation errors; deleted workspace %s.", ref)


def _create_workspace_resilient(workspace: TerraWorkspace, *, description: str) -> None:
    """Create the destination workspace, tolerating a slow/uncertain createWorkspace.

    Rawls createWorkspace can be slow under concurrent load, so the POST may either time out client-side
    or get a **5xx** from a proxy in front of Rawls (observed: ``502 Bad Gateway`` at ~120s under batch
    QC at ``--max-concurrent 5``) -- in both cases the workspace is often already created server-side, so
    aborting leaves an orphaned, import-less workspace. On a timeout/connection error OR a 5xx we
    therefore GET the workspace (retrying a not-yet-visible 404 or a transient 5xx/GET-timeout): if it
    exists with the empty ``authorizationDomain`` we requested we adopt it and continue into the import;
    if it cannot be confirmed after ``WORKSPACE_ADOPT_ATTEMPTS`` checks the create genuinely failed and we
    re-raise. A **4xx** (incl. ``409`` name-exists, ``403`` no-access) is a definitive error and stays
    fail-fast, as before.

    Safety: a workspace our POST just created must carry the empty ``authorizationDomain`` we requested
    (the import applies the real one later). If an adopted workspace already has a non-empty auth domain
    it is not the one we created -- refuse it (``SafetyError``) rather than import into an unexpected
    target.
    """
    namespace, name = workspace.billing_project, workspace.workspace_name
    try:
        # Empty auth domain (the import applies it). Enhanced bucket logging on: the bucket may receive
        # controlled-access data once the import applies the auth domain, after creation. Sent straight
        # to Rawls (Orchestration would only pass it through).
        workspace.create_workspace(
            attributes={"description": description},
            enhanced_bucket_logging=True,
            direct_to_rawls=True,
        )
        return
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
        create_exc = exc
        logger.warning(
            "createWorkspace for %s/%s did not return (%s); checking whether it was created "
            "server-side before giving up...",
            namespace,
            name,
            type(exc).__name__,
        )
    except requests.exceptions.HTTPError as exc:
        status = _http_status(exc)
        if status is None or status < 500:
            raise  # 4xx (incl. 409 name-exists / 403 no-access) or unknown -- definitive, fail-fast
        create_exc = exc
        logger.warning(
            "createWorkspace for %s/%s returned %s (gateway/server error -- likely a slow create behind "
            "a proxy); checking whether it was created server-side before giving up...",
            namespace,
            name,
            status,
        )
    # Confirm-or-adopt. A 404 means "not visible yet"; a transient 5xx or Timeout/ConnectionError on the
    # GET is the same contended condition that failed the create -- all just retry. Definitive 4xx propagates.
    # The confirm GETs get a short per-request timeout (the create itself ran with the longer one); the
    # original timeout is restored afterwards because the same workspace object is reused to delete it.
    create_timeout = workspace.request_util.timeout
    workspace.request_util.timeout = WORKSPACE_ADOPT_GET_TIMEOUT
    try:
        for attempt in range(1, WORKSPACE_ADOPT_ATTEMPTS + 1):
            ws = None
            try:
                ws = workspace.get_workspace_info().json()
            except requests.exceptions.HTTPError as get_exc:
                status = _http_status(get_exc)
                retryable = status == 404 or (status is not None and status >= 500)
                if not retryable:
                    raise  # a definitive 4xx (403/...) -- do not mask it
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                pass  # same load that failed the create; treat as not-yet-visible and retry
            if ws is not None:
                domains = workspace_auth_domains(ws)
                if domains:
                    raise SafetyError(
                        f"createWorkspace for {namespace}/{name} did not succeed and an existing workspace "
                        f"of that name has a non-empty auth domain {domains}; refusing to adopt it (a "
                        "just-created workspace must have none -- the import applies the auth domain)."
                    )
                logger.info(
                    "createWorkspace did not return cleanly but %s/%s exists server-side with an empty "
                    "auth domain; adopting it and continuing to the import.",
                    namespace,
                    name,
                )
                return
            if attempt < WORKSPACE_ADOPT_ATTEMPTS:
                time.sleep(WORKSPACE_ADOPT_POLL_SECONDS)
        # Never confirmed the workspace -- the create genuinely failed (or Rawls stayed unreachable).
        raise RuntimeError(
            f"createWorkspace for {namespace}/{name} did not succeed and the workspace could not be "
            f"confirmed created after {WORKSPACE_ADOPT_ATTEMPTS} checks. Re-run to retry."
        ) from create_exc
    finally:
        workspace.request_util.timeout = create_timeout


@dataclass(frozen=True)
class _RunSetup:
    """Shared per-run setup: resolved tier, ADC credentials, a bearer-token provider, the log file."""

    tier: ResolvedTier
    creds: Credentials
    google_token: Callable[[], str]
    log_file: Path
    identity: str  # the Sam-resolved Terra user the active credentials operate as (logged)


def _setup_run(
    snapshot_id: str,
    tier_name: Optional[str],
    config_path: Optional[Path],
    log_dir: Path,
    *,
    terra_billing_project: Optional[str] = None,
    billing_google_project_id: Optional[str] = None,
) -> _RunSetup:
    """Resolve settings, start logging, load ADC creds, and resolve the Terra user (shared by both flows)."""
    tier = resolve_settings(
        config_path,
        tier_name,
        terra_billing_project=terra_billing_project,
        billing_google_project_id=billing_google_project_id,
    )

    _logger, log_file = setup_logging(log_dir, tier.name, snapshot_id)
    log_run_start(
        _logger,
        version=__version__,
        tier=tier.name,
        snapshot_id=snapshot_id,
        terra_billing_project=tier.terra_billing_project,
        billing_google_project_id=tier.billing_google_project_id,
        log_file=str(log_file),
    )

    creds = credentials_for_tier(tier)
    identity = resolve_tier_identity(creds, tier)

    def google_token() -> str:
        return bearer_token(creds)

    return _RunSetup(
        tier=tier, creds=creds, google_token=google_token, log_file=log_file, identity=identity
    )


def _log_auth_verified(
    setup: _RunSetup, flow: str, snapshot_id: str, snapshot_name: str, consent_code: Optional[str]
) -> dict:
    """Log the ``--verify-auth`` confirmation and return its result dict (no export/import performed).

    Reached only after the full auth/authorization preflight has passed: the Terra-user resolution, the
    snapshot read (so the operator is entitled to this snapshot), the consent gate, the BigQuery-access
    check (``check_bigquery_access``), and -- for ade-qc -- the Azul-token check. A clear, self-contained
    "you are operating as X and may run this" line for an operator who switches identities/credentials
    between tiers and data programs.
    """
    access = "open-access" if is_open_access(consent_code) else "controlled-access (authorized)"
    logger.info(
        "✓ AUTH VERIFIED — %s, tier %s: operating as %s; snapshot %r (%s) is readable and "
        "%s (consentCode=%r). No export/import performed (--verify-auth).",
        flow,
        setup.tier.name,
        setup.identity,
        snapshot_name,
        snapshot_id,
        access,
        consent_code,
    )
    return {
        "verify_auth": True,
        "identity": setup.identity,
        "tier": setup.tier.name,
        "snapshot_name": snapshot_name,
        "consent_code": consent_code,
        "open_access": is_open_access(consent_code),
        "log_file": str(setup.log_file),
    }


def _azul_token_for_run(
    setup: _RunSetup,
    azul_token_bucket: Optional[str],
    snapshot_id: str,
    consent_code: Optional[str],
    controlled: bool,
) -> Optional[str]:
    """The Azul token for this ade-qc run, or ``None`` to call Azul anonymously.

    Azul rejects gcloud ADC tokens, so it needs its own interactive token (see ``azul-login``), stored
    per user in GCS. Only controlled-access data needs it:

    - **controlled-access**: the token must be present, valid, and not about to expire, or the run
      stops (``SafetyError`` for a missing token, ``AzulTokenError`` otherwise; both exit 2) -- before
      any signed URL is generated. Anonymous Azul cannot fetch controlled data.
    - **open-access**: a usable token is used; a missing, unreadable, expired, or soon-to-expire one is
      logged and Azul is called anonymously. An old token left in the bucket must not stop runs that
      never needed it (a batch launched from one ``azul-login`` outlives the ~1 h token).
    """
    tier = setup.tier
    try:
        token_uri = azul_token_uri(setup.identity, azul_token_bucket)
        azul_token = read_azul_token(setup.creds, token_uri)
        if azul_token is None:
            if controlled:
                raise SafetyError(
                    f"Snapshot {snapshot_id} is controlled-access (consentCode={consent_code!r}) but "
                    f"no Azul token at {token_uri}; controlled-access data requires a token (run "
                    "`anvil-release-qc azul-login`). Aborting before any signed URL is generated."
                )
            logger.info(
                "No Azul token at %s; the snapshot is open-access, so calling Azul without a token.",
                token_uri,
            )
            return None
        info = validate_azul_token(
            azul_token,
            expected_azp=expected_client_id(tier),
            min_remaining_seconds=MIN_TOKEN_SECONDS_FOR_RUN,
        )
    except AzulTokenError as exc:
        if controlled:
            logger.error("%s", exc)
            raise
        logger.warning(
            "Azul token not usable (%s); the snapshot is open-access, so calling Azul without a token.",
            exc,
        )
        return None
    except SafetyError as exc:
        logger.error("%s", exc)
        raise
    logger.info(
        "Azul token OK (%s): account %s, azp matches, expires in %ss.",
        token_uri,
        info.get("email"),
        info.get("expires_in"),
    )
    return azul_token


def _create_import_and_qc(
    *,
    setup: _RunSetup,
    snapshot_id: str,
    name: str,
    bq_project: str,
    bq_dataset: str,
    signed_url: SignedUrl,
    filetype: str,
    import_options: Optional[dict],
    allowed_prefixes: tuple[str, ...],
    infix: str,
    description: str,
    durations: dict[str, float],
    keep_workspace: bool = False,
) -> dict:
    """Shared tail for both flows: create the workspace, hand off the signed URL to the import, wait,
    then QC the workspace against the snapshot.

    Identical for ade-qc and tdr-qc -- only the signed-URL source, importJob ``filetype``/``options``,
    provenance ``allowed_prefixes``, workspace ``infix``, and ``description`` differ (passed in).
    """
    tier = setup.tier
    google_token = setup.google_token

    # Rawls: create the destination workspace (empty auth domain; the import applies it).
    ws_name = workspace_name(name, infix=infix)
    workspace = make_terra_workspace(
        tier, google_token, tier.terra_billing_project, ws_name, timeout=RAWLS_TIMEOUT
    )
    logger.info("Creating workspace %s/%s", tier.terra_billing_project, ws_name)
    try:
        with stage_timer("workspace_create", durations):
            _create_workspace_resilient(
                workspace,
                description=description,
            )
        # Stable, greppable marker for the created workspace, logged BEFORE the import so it is present
        # even if the import later fails (the workspace is retained then). The WDL parses it into the
        # workspace_namespace/workspace_name data-table columns -- for investigating a retained workspace,
        # cross-operator discovery/access of another operator's run, or (bulk) cleanup. namespace + name are both from
        # [A-Za-z0-9_-] (no spaces/slashes), so the single '/' splits them cleanly.
        logger.info("QC workspace: %s/%s", tier.terra_billing_project, ws_name)

        # Firecloud: import and wait for the job to succeed, on the same toolkit workspace (Firecloud
        # Orchestration host; its RAWLS_TIMEOUT per-request timeout gives the import submit/polls headroom).
        # Verify the signed URL is delivered only to this tier's import service, and is from the
        # expected source, before handing it over -- defense against a controlled signed URL reaching a
        # wrong/dev destination (a Federal DMI). See safety.verify_pfb_handoff.
        verify_pfb_handoff(
            signed_url,
            tier_name=tier.name,
            expected_firecloud_host=urlsplit(SERVICE_URLS[tier.name]["firecloud"]).netloc,
            destination_host=urlsplit(workspace.terra_link).netloc,
            allowed_prefixes=allowed_prefixes,
        )
        with stage_timer("import", durations):
            submit = submit_import_job(
                workspace,
                signed_url,
                filetype=filetype,
                options=import_options,
            )
            job_id = import_job_id(submit)
            logger.info("Import job submitted: %s", job_id)
            wait_for_import(workspace, job_id)

        logger.info("Export/import complete. Workspace: %s/%s", tier.terra_billing_project, ws_name)

        # QC: compare the AW data tables to the TDR snapshot (T1-T2) and verify the auth domain. (QC is
        # not a timed stage -- quick, not a user-experienced delay.)
        qc = run_qc_comparison(
            creds=setup.creds,
            tier=tier,
            snapshot_id=snapshot_id,
            bq_project=bq_project,
            bq_dataset=bq_dataset,
            namespace=tier.terra_billing_project,
            workspace_name=ws_name,
            token_provider=google_token,
        )
        logger.info("QC report:\n%s", qc.render())
        if qc.passed and keep_workspace:
            logger.info(
                "QC passed; keeping workspace %s/%s (keep_workspace is set).",
                tier.terra_billing_project,
                ws_name,
            )
        elif qc.passed:
            # No validation errors: the QC workspace has served its purpose, so clean it up.
            _delete_workspace(workspace)
        else:
            # Validation errors: leave the workspace as-is so the failure can be investigated.
            logger.warning(
                "QC FAILED for %s/%s -- see the report above. The workspace is retained for review.",
                tier.terra_billing_project,
                ws_name,
            )
        return {
            "workspace_namespace": tier.terra_billing_project,
            "workspace_name": ws_name,
            "snapshot_name": name,
            "qc_passed": qc.passed,
            "durations": durations,
            "log_file": str(setup.log_file),
        }
    finally:
        # End-of-run summary of the user-experienced stage delays (minutes), appended to the QC report
        # and parsed into the WDL duration outputs. In a `finally` so it surfaces even when the import
        # fails/times out -- the partial durations (e.g. the ~2h import-until-timeout) are exactly what
        # an operator needs to triage a failure.
        log_stage_summary(durations)


def run_ade_qc(
    snapshot_id: str,
    tier_name: Optional[str],
    config_path: Optional[Path] = None,
    log_dir: Path = Path("logs"),
    dry_run: bool = False,
    catalog: Optional[str] = None,
    allow_controlled_access: bool = False,
    keep_workspace: bool = False,
    azul_token_bucket: Optional[str] = None,
    verify_auth: bool = False,
    terra_billing_project: Optional[str] = None,
    billing_google_project_id: Optional[str] = None,
) -> dict:
    """Run the ADE/Azul export/import flow for one TDR snapshot. Returns the created workspace + log path.

    ``verify_auth`` is an auth/authorization preflight: it resolves the Terra user, reads the snapshot,
    checks the consent gate, checks the Azul token (required for controlled-access only; see
    ``_azul_token_for_run``), and verifies BigQuery access
    (``check_bigquery_access``), then logs a confirmation and returns -- **before** any export, signed
    URL, workspace, or import. ``dry_run`` (weaker) stops after Azul returns the signed URL (steps 1-3)
    -- no workspace is created and no import is run.

    ``allow_controlled_access`` opts in to running on non-open-access snapshots (default off = fail
    closed, open-access only; see ``safety.assert_consent_permitted``). The Azul token is read from
    ``gs://<azul_token_bucket>/azul_token/<username>.txt`` for the Sam-resolved user running this
    (``azul_auth.azul_token_uri``; bucket defaults to ``DEFAULT_AZUL_TOKEN_BUCKET``).
    """
    setup = _setup_run(
        snapshot_id,
        tier_name,
        config_path,
        log_dir,
        terra_billing_project=terra_billing_project,
        billing_google_project_id=billing_google_project_id,
    )
    tier = setup.tier
    google_token = setup.google_token

    # 1. TDR: retrieve the snapshot (name + BigQuery access info).
    tdr = make_tdr(tier, google_token)
    snapshot = tdr.get_snapshot_info(snapshot_id, info_to_include=SNAPSHOT_INCLUDE).json()
    name = snapshot.get("name")

    # SAFETY GATE (layer 1): only explicitly open-access snapshots proceed UNLESS controlled-access was
    # explicitly authorized for this run (allow_controlled_access). The Azul PFB signed URL grants direct
    # access to an NIH study's controlled-access data; mishandling it (e.g. a prod URL into the insecure
    # dev tier) is a Federal Data Management Incident. Controlled-access is security-team approved but
    # gated behind the explicit opt-in; layers 2-4 (containment, hand-off, bearer-pin) apply regardless.
    consent_code = snapshot.get("consentCode")
    try:
        assert_consent_permitted(
            snapshot_id, consent_code, allow_controlled_access=allow_controlled_access
        )
    except ControlledAccessNotApprovedError as exc:
        logger.error("%s", exc)
        raise
    # Label and enforce off the ACTUAL consentCode (not just the opt-in): an open-access snapshot is
    # never mislabeled "controlled" when the flag is set.
    controlled = not is_open_access(consent_code)
    if controlled:
        logger.warning(
            "CONTROLLED-ACCESS run AUTHORIZED (allow_controlled_access=True): snapshot %s, "
            "consentCode=%r, tier %s. The PFB signed URL grants direct controlled-data access; "
            "hand-off verification and bearer-pinning still apply.",
            snapshot_id,
            consent_code,
            tier.name,
        )
    else:
        logger.info("Consent gate OK: snapshot is open-access (consentCode=%r).", consent_code)

    # Azul token: needed only for controlled-access data. Checked after the consent gate (so we know
    # which kind of snapshot this is) and before any BigQuery work or signed URL.
    azul_token = _azul_token_for_run(setup, azul_token_bucket, snapshot_id, consent_code, controlled)

    # BigQuery reachability preflight: confirm jobs can run in billing_google_project_id (a trivial
    # SELECT 1) so a wrong project fails cleanly here -- including under --verify-auth -- rather than as
    # a mid-run traceback. See check_bigquery_access.
    check_bigquery_access(setup.creds, tier.billing_google_project_id)

    # Auth/authorization preflight: identity + snapshot read + consent + Azul token + BigQuery all
    # verified above. Stop here -- before any export/signed URL/workspace/import.
    if verify_auth:
        return _log_auth_verified(setup, "ade-qc", snapshot_id, name, consent_code)

    bq_project, bq_dataset = snapshot_bigquery_access(snapshot)
    logger.info("Snapshot '%s' -> BigQuery %s.%s", name, bq_project, bq_dataset)

    # Data-volume metrics from the snapshot (logged now, before the export/import, so they are
    # available even if a later step fails). Excludes system + empty tables; see snapshot_data_volume.
    volume = snapshot_data_volume(
        setup.creds,
        bq_project,
        bq_dataset,
        tier.billing_google_project_id,
        ignore_tables=TDR_SYSTEM_TABLES,
    )

    # 2. BigQuery: resolve the Azul dataset_id from the snapshot (system of record).
    dataset_id = resolve_dataset_id(
        setup.creds, bq_project, bq_dataset, tier.billing_google_project_id
    )

    # Azul reindexing preflight (ade-qc only). During a UCSC/Azul (re)index the manifest API still
    # returns 200 but the manifest is EMPTY/incomplete (Azul is unaware of the in-progress index), which
    # makes QC results unreliable and surfaces later as a confusing import "not found or empty" failure.
    # Fail fast on a detected (re)index -- AzulReindexingError -> CLI exit 2 (retryable). A health-endpoint
    # error is NOT fatal here: a transient blip must not block a run, and a genuine reindex is still caught
    # by the import backstop -- so we log and proceed. Covers dry runs too (a dry run also builds a
    # manifest). See azul_auth.assert_azul_not_reindexing.
    try:
        assert_azul_not_reindexing(tier.url("azul"))
    except AzulReindexingError as exc:
        logger.error("%s", exc)
        raise
    except (requests.RequestException, ValueError) as exc:  # network blip / malformed health response
        logger.warning("Could not check Azul indexing status (%s); proceeding.", exc)

    # 3. Azul: generate the PFB manifest and obtain the signed S3 URL (token validated above).
    durations: dict[str, float] = {}
    azul = AzulClient(tier.url("azul"), lambda: azul_token, catalog=catalog)
    with stage_timer("azul_manifest", durations):
        signed_url = azul.request_pfb_manifest(dataset_id)

    if dry_run:
        location = signed_url.location  # scheme+host+path only; the signed query stays contained
        logger.info(
            "Dry run: export side validated (TDR -> BigQuery -> Azul). Signed PFB URL at %s. "
            "Skipping workspace creation and import.",
            location,
        )
        log_stage_summary(durations)  # export stage only on a dry run
        return {
            "dry_run": True,
            "snapshot_name": name,
            "bigquery": f"{bq_project}.{bq_dataset}",
            "dataset_id": dataset_id,
            "signed_url_location": location,
            "durations": durations,
            "log_file": str(setup.log_file),
            **asdict(volume),
        }

    return {
        **_create_import_and_qc(
            setup=setup,
            snapshot_id=snapshot_id,
            name=name,
            bq_project=bq_project,
            bq_dataset=bq_dataset,
            signed_url=signed_url,
            filetype="pfb",
            import_options=None,
            allowed_prefixes=SIGNED_URL_ALLOWED_PREFIXES.get(tier.name, ()),
            infix=ADE_NAME_INFIX,
            description=f"AnVIL Data Release QC export of {name}",
            durations=durations,
            keep_workspace=keep_workspace,
        ),
        **asdict(volume),
    }


def run_tdr_qc(
    snapshot_id: str,
    tier_name: Optional[str],
    config_path: Optional[Path] = None,
    log_dir: Path = Path("logs"),
    dry_run: bool = False,
    allow_controlled_access: bool = False,
    keep_workspace: bool = False,
    verify_auth: bool = False,
    terra_billing_project: Optional[str] = None,
    billing_google_project_id: Optional[str] = None,
) -> dict:
    """Run the TDR direct-export + QC flow for one TDR snapshot. Returns the created workspace + log path.

    Exports the snapshot DIRECTLY from TDR (no ADE/Azul, no Azul token): TDR snapshot export -> signed
    manifest.json -> Terra import (filetype ``tdrexport``) -> QC. Uses Terra/ADC tokens throughout. For
    very large datasets that fail to export via ADE/Azul.

    ``verify_auth`` is an auth/authorization preflight: it resolves the Terra user, reads the snapshot,
    checks the consent gate, and verifies BigQuery access (``check_bigquery_access``), then logs a
    confirmation and returns -- **before** any export, signed URL, workspace, or import. ``dry_run``
    (weaker) stops after the export manifest is obtained -- no
    workspace is created and no import is run. ``allow_controlled_access`` opts in to running on
    non-open-access snapshots (default off = fail closed, open-access only); no Azul token is needed
    (the operator's own Terra credentials must grant access to the controlled data). See
    ``safety.assert_consent_permitted``.
    """
    setup = _setup_run(
        snapshot_id,
        tier_name,
        config_path,
        log_dir,
        terra_billing_project=terra_billing_project,
        billing_google_project_id=billing_google_project_id,
    )
    tier = setup.tier
    google_token = setup.google_token

    # 1. TDR: retrieve the snapshot (name, consentCode, BigQuery access info).
    tdr = make_tdr(tier, google_token)
    snapshot = tdr.get_snapshot_info(snapshot_id, info_to_include=SNAPSHOT_INCLUDE).json()
    name = snapshot.get("name")

    # SAFETY GATE (layer 1): only explicitly open-access snapshots proceed UNLESS controlled-access was
    # explicitly authorized for this run (allow_controlled_access). The TDR export signed URL grants
    # direct access to the snapshot's data; mishandling it (e.g. a prod URL into the insecure dev tier)
    # is a Federal DMI. Controlled-access is security-team approved, gated behind the explicit opt-in;
    # layers 2-4 apply regardless. Unlike ade-qc there is no Azul token -- the operator's own Terra
    # credentials must already grant access to the controlled data (TDR /export 403s otherwise), and the
    # import applies the snapshot's auth domain to the workspace independently of tdrSyncPermissions
    # (verified post-import by the QC auth-domain check). Runs before any export/signed URL is generated.
    consent_code = snapshot.get("consentCode")
    try:
        assert_consent_permitted(
            snapshot_id, consent_code, allow_controlled_access=allow_controlled_access
        )
    except ControlledAccessNotApprovedError as exc:
        logger.error("%s", exc)
        raise
    if is_open_access(consent_code):
        logger.info("Consent gate OK: snapshot is open-access (consentCode=%r).", consent_code)
    else:
        logger.warning(
            "CONTROLLED-ACCESS run AUTHORIZED (allow_controlled_access=True): snapshot %s, "
            "consentCode=%r, tier %s. The TDR export signed URL grants direct controlled-data access; "
            "hand-off verification and bearer-pinning still apply. The import applies the snapshot's "
            "auth domain (verified by the QC auth-domain check).",
            snapshot_id,
            consent_code,
            tier.name,
        )

    # BigQuery reachability preflight: confirm jobs can run in billing_google_project_id (a trivial
    # SELECT 1) so a wrong project fails cleanly here -- including under --verify-auth -- rather than as
    # a mid-run traceback. See check_bigquery_access.
    check_bigquery_access(setup.creds, tier.billing_google_project_id)

    # Auth/authorization preflight: identity + snapshot read + consent + BigQuery all verified above.
    # Stop here -- before any export/signed URL/workspace/import.
    if verify_auth:
        return _log_auth_verified(setup, "tdr-qc", snapshot_id, name, consent_code)

    bq_project, bq_dataset = snapshot_bigquery_access(snapshot)
    logger.info("Snapshot '%s' -> BigQuery %s.%s", name, bq_project, bq_dataset)

    # Data-volume metrics from the snapshot (logged now, before the export/import, so they are
    # available even if a later step fails). Excludes system + empty tables; see snapshot_data_volume.
    volume = snapshot_data_volume(
        setup.creds,
        bq_project,
        bq_dataset,
        tier.billing_google_project_id,
        ignore_tables=TDR_SYSTEM_TABLES,
    )

    # 2-3. TDR: export the snapshot (async) and obtain the signed manifest.json URL.
    durations: dict[str, float] = {}
    with stage_timer("tdr_export", durations):
        job = tdr.export_snapshot(
            snapshot_id,
            export_gs_paths=EXPORT_GS_PATHS,
            validate_primary_key_uniqueness=VALIDATE_PRIMARY_KEY_UNIQUENESS,
        ).json()
        job_id = job.get("id")
        if not job_id:
            raise ValueError(f"Could not find a job id in the TDR export response: {job}")
        logger.info("TDR export job submitted: %s", job_id)
        wait_for_export_job(tdr, job_id)
        signed_url = export_manifest_url(tdr.get_job_result(job_id).json())

    if dry_run:
        location = signed_url.location  # scheme+host+path only; the signed query stays contained
        logger.info(
            "Dry run: export side validated (TDR snapshot export). Signed manifest URL at %s. "
            "Skipping workspace creation and import.",
            location,
        )
        log_stage_summary(durations)  # export stage only on a dry run
        return {
            "dry_run": True,
            "snapshot_name": name,
            "bigquery": f"{bq_project}.{bq_dataset}",
            "signed_url_location": location,
            "durations": durations,
            "log_file": str(setup.log_file),
            **asdict(volume),
        }

    return {
        **_create_import_and_qc(
            setup=setup,
            snapshot_id=snapshot_id,
            name=name,
            bq_project=bq_project,
            bq_dataset=bq_dataset,
            signed_url=signed_url,
            filetype=TDR_IMPORT_FILETYPE,
            import_options={"tdrSyncPermissions": TDR_SYNC_PERMISSIONS},
            allowed_prefixes=tdr_export_allowed_prefixes(bq_project),
            infix=TDR_NAME_INFIX,
            description=f"AnVIL Data Release TDR-export QC of {name}",
            durations=durations,
            keep_workspace=keep_workspace,
        ),
        **asdict(volume),
    }
