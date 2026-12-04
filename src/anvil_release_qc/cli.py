"""Command-line entrypoint (Typer).

anvil-release-qc ade-qc --snapshot-id <id> [--tier dev|prod] [--catalog <cat>] [--azul-token-bucket <b>] \
    [--dry-run] [--verify-auth]
anvil-release-qc tdr-qc --snapshot-id <id> [--tier dev|prod] [--dry-run] [--verify-auth]
anvil-release-qc azul-login [--tier dev|prod] [--azul-token-bucket <b>] [--from-curl] [--no-open]
anvil-release-qc load-release-table --release <N> [--sheet <id|url>] [--worksheet <tab>] \
    [--billing-project <ns>] [--workspace-name <name>] [--sheets-sa-secret <secret>] \
    [--set-batch-size <n>] [--dry-run]

Every command also takes [--billing-project <p>] [--billing-google-project-id <id>] (prod defaults:
anvil-developer-work / terra-ec38e08d) and an optional local [--config path] (see config.py).
"""

from __future__ import annotations

import sys
import webbrowser
from pathlib import Path
from typing import Optional

import typer

from anvil_release_qc import __version__
from anvil_release_qc.auth import bearer_token, credentials_for_tier, resolve_tier_identity
from anvil_release_qc.azul_auth import (
    DEFAULT_AZUL_TOKEN_BUCKET,
    AzulReindexingError,
    AzulTokenError,
    azul_token_uri,
    expected_client_id,
    extract_bearer_token,
    validate_azul_token,
    write_azul_token,
)
from anvil_release_qc.bigquery import BigQueryAccessError
from anvil_release_qc.clients.toolkit import make_terra_workspace
from anvil_release_qc.config import (
    DEFAULT_BILLING,
    DEFAULT_CONFIG_PATH,
    DEFAULT_TIER,
    resolve_settings,
)
from anvil_release_qc.logging_setup import log_run_start, setup_simple_logging
from anvil_release_qc.pipeline import run_ade_qc, run_tdr_qc
from anvil_release_qc.workspace_limits import run_workspace_create_delete, limits_workspace_name
from anvil_release_qc.release_table import (
    DEFAULT_SET_BATCH_SIZE,
    DEFAULT_SHEETS_SA_SECRET,
    DEFAULT_SPREADSHEET_ID,
    DEFAULT_WORKSHEET,
    DEFAULT_WORKSPACE_NAME,
    DEFAULT_WORKSPACE_NAMESPACE,
    ReleaseSheetError,
    load_release_table,
)
from anvil_release_qc.safety import SafetyError

app = typer.Typer(
    help="AnVIL Data Release QC: export a TDR snapshot to a Terra workspace and verify it.",
    no_args_is_help=True,
)


_PROD = DEFAULT_BILLING[DEFAULT_TIER]

# Shared options (Typer OptionInfo objects are plain metadata, safe to reuse across commands).
TIER_OPT = typer.Option(
    None,
    "--tier",
    "-t",
    help=f"Tier (dev|prod). Defaults to the local config's default_tier, else {DEFAULT_TIER}.",
)
CONFIG_OPT = typer.Option(
    None,
    "--config",
    "-c",
    help=f"Optional local YAML config. Default: {DEFAULT_CONFIG_PATH} if it exists, else none.",
)
BILLING_PROJECT_OPT = typer.Option(
    None,
    "--billing-project",
    help="Terra billing project (workspace namespace) for created workspaces. "
    f"Default (prod): {_PROD['terra_billing_project']}.",
)
AZUL_TOKEN_BUCKET_OPT = typer.Option(
    DEFAULT_AZUL_TOKEN_BUCKET,
    "--azul-token-bucket",
    help="GCS bucket holding each operator's Azul token at azul_token/<username>.txt (<username> = "
    "your Terra email before the @).",
)
BILLING_GOOGLE_PROJECT_OPT = typer.Option(
    None,
    "--billing-google-project-id",
    help="Google Cloud project id that BigQuery jobs run in / are billed to. "
    f"Default (prod): {_PROD['billing_google_project_id']}.",
)


@app.callback()
def main() -> None:
    """AnVIL Data Release QC commands."""


@app.command("ade-qc")
def ade_qc(
    snapshot_id: str = typer.Option(
        ..., "--snapshot-id", "-s", help="TDR snapshot id (the input / system of record)."
    ),
    tier: Optional[str] = TIER_OPT,
    config: Optional[Path] = CONFIG_OPT,
    billing_project: Optional[str] = BILLING_PROJECT_OPT,
    billing_google_project_id: Optional[str] = BILLING_GOOGLE_PROJECT_OPT,
    catalog: Optional[str] = typer.Option(
        None,
        "--catalog",
        help="Azul catalog (the data release). Omit in dev (uses the default); set in prod, e.g. --catalog anvil15.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate the export side only (TDR -> BigQuery -> Azul); create no workspace, run no import.",
    ),
    allow_controlled_access: bool = typer.Option(
        False,
        "--allow-controlled-access",
        help="Opt in to controlled-access snapshots (any consentCode). Default off = open-access only.",
    ),
    keep_workspace: bool = typer.Option(
        False,
        "--keep-workspace",
        help="Keep the created QC workspace even when QC passes. Default off = the workspace is deleted "
        "after a passing QC (and always retained when QC fails).",
    ),
    azul_token_bucket: str = AZUL_TOKEN_BUCKET_OPT,
    verify_auth: bool = typer.Option(
        False,
        "--verify-auth",
        help="Auth preflight: verify identity + Azul token + snapshot access + consent + BigQuery "
        "access, then exit (no export, no signed URL). A quick check before committing to a run.",
    ),
) -> None:
    """Run the ADE/Azul export/import + QC flow for one TDR snapshot."""
    try:
        result = run_ade_qc(
            snapshot_id=snapshot_id,
            tier_name=tier,
            config_path=config,
            dry_run=dry_run,
            catalog=catalog,
            allow_controlled_access=allow_controlled_access,
            keep_workspace=keep_workspace,
            azul_token_bucket=azul_token_bucket,
            verify_auth=verify_auth,
            terra_billing_project=billing_project,
            billing_google_project_id=billing_google_project_id,
        )
    except (SafetyError, BigQueryAccessError, AzulReindexingError, AzulTokenError) as exc:
        # Safety gate (consent / signed-URL hand-off), BigQuery preflight, Azul-reindexing preflight, or
        # an unreadable/unusable Azul token -- see safety.py / bigquery.check_bigquery_access /
        # azul_auth.assert_azul_not_reindexing / azul_auth.read_azul_token + validate_azul_token.
        # All are "cannot run now" aborts (exit 2, retryable), not a QC verdict. Clean message, no traceback.
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    if (
        result.get("qc_passed") is False
    ):  # absent on dry runs; only a real QC failure exits non-zero
        raise typer.Exit(1)


@app.command("tdr-qc")
def tdr_qc(
    snapshot_id: str = typer.Option(
        ..., "--snapshot-id", "-s", help="TDR snapshot id (the input / system of record)."
    ),
    tier: Optional[str] = TIER_OPT,
    config: Optional[Path] = CONFIG_OPT,
    billing_project: Optional[str] = BILLING_PROJECT_OPT,
    billing_google_project_id: Optional[str] = BILLING_GOOGLE_PROJECT_OPT,
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate the export side only (TDR snapshot export); create no workspace, run no import.",
    ),
    allow_controlled_access: bool = typer.Option(
        False,
        "--allow-controlled-access",
        help="Opt in to controlled-access snapshots (any consentCode). Default off = open-access only.",
    ),
    keep_workspace: bool = typer.Option(
        False,
        "--keep-workspace",
        help="Keep the created QC workspace even when QC passes. Default off = the workspace is deleted "
        "after a passing QC (and always retained when QC fails).",
    ),
    verify_auth: bool = typer.Option(
        False,
        "--verify-auth",
        help="Auth preflight: verify identity + snapshot access + consent + BigQuery access, then exit "
        "(no export, no signed URL). A quick check before committing to a run.",
    ),
) -> None:
    """Run the TDR direct-export + QC flow for one TDR snapshot.

    Exports the snapshot directly from TDR (no ADE/Azul, no Azul token), imports it into a new Analysis
    Workspace, and verifies it (AW vs snapshot + auth-domain) -- for very large datasets that fail to
    export via ADE/Azul. Open-access by default; controlled-access via --allow-controlled-access (no
    Azul token needed -- your own Terra credentials must grant access to the controlled data).
    """
    try:
        result = run_tdr_qc(
            snapshot_id=snapshot_id,
            tier_name=tier,
            config_path=config,
            dry_run=dry_run,
            allow_controlled_access=allow_controlled_access,
            keep_workspace=keep_workspace,
            verify_auth=verify_auth,
            terra_billing_project=billing_project,
            billing_google_project_id=billing_google_project_id,
        )
    except (SafetyError, BigQueryAccessError) as exc:
        # Safety gate (consent / signed-URL hand-off) or BigQuery preflight failure -- see safety.py /
        # bigquery.check_bigquery_access. Clean message, no traceback.
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    if (
        result.get("qc_passed") is False
    ):  # absent on dry runs; only a real QC failure exits non-zero
        raise typer.Exit(1)


@app.command("workspace-create-delete")
def workspace_create_delete_cmd(
    index: int = typer.Option(..., "--index", min=1, help="1-based workspace number (Test_Workspace_<index>)."),
    total: int = typer.Option(..., "--total", min=1, help="Total number of workspaces in this test (sets name padding)."),
    result_file: Optional[Path] = typer.Option(None, "--result-file", help="Write the result as JSON here."),
    table_name: Optional[str] = typer.Option(
        None, "--table-name", help="Upsert this run's result as one row of this data table."
    ),
    results_workspace_namespace: str = typer.Option(
        DEFAULT_WORKSPACE_NAMESPACE, "--results-workspace-namespace", help="Namespace of the workspace holding the table."
    ),
    results_workspace_name: str = typer.Option(
        DEFAULT_WORKSPACE_NAME, "--results-workspace-name", help="Workspace holding the table."
    ),
    tier: Optional[str] = TIER_OPT,
    config: Optional[Path] = CONFIG_OPT,
    billing_project: Optional[str] = "ops-integration-billing",
) -> None:
    """Create one empty Terra workspace (Test_Workspace_NN), delete it, and time both (POD-3437 limits test)."""
    resolved = resolve_settings(config, tier, terra_billing_project=billing_project, require=("terra_billing_project",))
    _logger = setup_simple_logging()
    name = limits_workspace_name(index, total)
    log_run_start(
        _logger, version=__version__, command="workspace-create-delete", tier=resolved.name,
        workspace=f"{resolved.terra_billing_project}/{name}",
    )
    creds = credentials_for_tier(resolved)
    resolve_tier_identity(creds, resolved)
    result = run_workspace_create_delete(tier=resolved, token_provider=lambda: bearer_token(creds), workspace_name=name, billing_project=billing_project, result_file=result_file, results_workspace=(results_workspace_namespace, results_workspace_name), table_name=table_name)
    if result.error:
        raise typer.Exit(1)


@app.command("azul-login")
def azul_login(
    tier: Optional[str] = TIER_OPT,
    config: Optional[Path] = CONFIG_OPT,
    azul_token_bucket: str = AZUL_TOKEN_BUCKET_OPT,
    from_curl: bool = typer.Option(
        False,
        "--from-curl",
        help="Read the Swagger 'curl' command from stdin and extract the bearer token.",
    ),
    open_browser: bool = typer.Option(
        True,
        "--open/--no-open",
        help="Open the Azul Swagger UI in a browser (like gcloud auth login).",
    ),
) -> None:
    """Capture an Azul access token via interactive browser login and upload it for your runs.

    Azul needs a Google access token issued to *its own* OAuth client (a plain gcloud ADC token is
    rejected). This opens the Azul Swagger UI, you sign in and copy the token, and it is validated
    (azp, expiry) and uploaded to gs://<bucket>/azul_token/<username>.txt -- where every ade-qc run
    you start (locally or as a Terra workflow) reads it. See docs/export_import_flow.md.
    """
    resolved = resolve_settings(config, tier, require=())  # billing is unused here
    creds = credentials_for_tier(resolved)
    user = resolve_tier_identity(creds, resolved)
    token_uri = azul_token_uri(user, azul_token_bucket)
    swagger_url = resolved.url("azul").rstrip("/") + "/"
    client_id = expected_client_id(resolved)

    typer.echo(f"Azul login for tier '{resolved.name}' as {user} (token → {token_uri}):")
    typer.echo(f"  1. In the Azul Swagger UI, click Authorize and sign in as {user}.")
    typer.echo("  2. Expand any GET operation, click 'Try it out', then 'Execute'.")
    typer.echo("  3. In the 'Curl' box, copy the value after 'Authorization: Bearer'.")
    if open_browser:
        webbrowser.open(swagger_url)
    else:
        typer.echo(f"  (open: {swagger_url})")

    if from_curl:
        typer.echo("Paste the curl command, then press Ctrl-D:")
        raw = sys.stdin.read()
    else:
        raw = typer.prompt("Paste the Azul access token (or the Swagger curl line)")

    try:
        token = extract_bearer_token(raw)
        info = validate_azul_token(token, expected_azp=client_id)
        token_owner = info.get("email") or ""
        if token_owner.lower() != user.lower():
            typer.secho(
                f"Warning: this token belongs to {token_owner!r}, not {user!r}; it will still be stored "
                f"at {token_uri} and used for {user}'s runs.",
                fg=typer.colors.YELLOW,
                err=True,
            )
        write_azul_token(creds, token_uri, resolved, token, info)
    except AzulTokenError as exc:
        typer.secho(f"Token rejected: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc

    minutes = int(info.get("expires_in", 0)) // 60
    typer.secho(
        f"Stored token for {info.get('email')} at {token_uri} (expires in ~{minutes} min).",
        fg=typer.colors.GREEN,
    )


@app.command("load-release-table")
def load_release_table_cmd(
    release: int = typer.Option(
        ..., "--release", "-r", min=1, help="AnVIL release number, e.g. 16 for the Anvil16 column."
    ),
    sheet: str = typer.Option(
        DEFAULT_SPREADSHEET_ID,
        "--sheet",
        help="Release-tracking Google Sheet: spreadsheet id or URL.",
    ),
    worksheet: str = typer.Option(DEFAULT_WORKSHEET, "--worksheet", help="Tab to read."),
    sheets_sa_secret: str = typer.Option(
        DEFAULT_SHEETS_SA_SECRET,
        "--sheets-sa-secret",
        help="Secret Manager secret version holding the service account key used to read the sheet "
        "(the sheet must be shared with that account). Pass '' to read it as your own ADC instead.",
    ),
    billing_project: str = typer.Option(
        DEFAULT_WORKSPACE_NAMESPACE,
        "--billing-project",
        "--workspace-namespace",
        help="Terra billing project (namespace) of the workspace to load the table into.",
    ),
    workspace_name: str = typer.Option(
        DEFAULT_WORKSPACE_NAME, "--workspace-name", help="Terra workspace to load the table into."
    ),
    set_batch_size: int = typer.Option(
        DEFAULT_SET_BATCH_SIZE,
        "--set-batch-size",
        min=1,
        help="Snapshots per row of the anvil<N>_qc_set table (the release's rows, in sheet order, "
        "split into sets of at most this many).",
    ),
    tier: Optional[str] = TIER_OPT,
    config: Optional[Path] = CONFIG_OPT,
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Read the sheet and log the rows; upload nothing."
    ),
) -> None:
    """Load a release's snapshots from the release-tracking sheet into the anvil<N>_qc data table.

    Reads every row with Anvil<N> = 1 on the sheet's tab and upserts it into table anvil<N>_qc
    (id column anvil<N>_qc_id = the snapshot id; plus catalog = anvil<N>, first_release, public,
    schema_version, snapshot_id, snapshot_name), then upserts table anvil<N>_qc_set: those rows in
    sets of at most --set-batch-size (default 150), anvil<N>_qc_set_1, _2, ... Existing rows are
    updated, never deleted.
    """
    resolved = resolve_settings(config, tier, require=())  # billing is unused here
    _logger = setup_simple_logging()
    log_run_start(
        _logger,
        version=__version__,
        command="load-release-table",
        tier=resolved.name,
        release=release,
        worksheet=worksheet,
        workspace=f"{billing_project}/{workspace_name}",
        set_batch_size=set_batch_size,
        dry_run=dry_run,
    )
    creds = credentials_for_tier(resolved)
    resolve_tier_identity(creds, resolved)
    workspace = None
    if not dry_run:
        workspace = make_terra_workspace(
            resolved, lambda: bearer_token(creds), billing_project, workspace_name
        )
    try:
        load_release_table(
            release,
            sheet=sheet,
            worksheet=worksheet,
            workspace=workspace,
            dry_run=dry_run,
            sheets_sa_secret=sheets_sa_secret,
            secret_credentials=creds,
            set_batch_size=set_batch_size,
        )
    except ReleaseSheetError as exc:
        _logger.error("%s", exc)
        raise typer.Exit(1) from exc


if __name__ == "__main__":
    app()
