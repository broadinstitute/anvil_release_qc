version 1.0

# Load one AnVIL release's snapshots from the release-tracking Google Sheet into a Terra data table.
# Runs `anvil-release-qc load-release-table`.
#
# Reads every row of the sheet's tab (default "AnVIL Prod") whose Anvil<release> column is 1 and
# upserts it into table anvil<release>_qc of billing_project/workspace_name (default
# anvil-developer-work/anvil_release_qc), keyed by anvil<release>_qc_id = the snapshot id, with columns
# catalog (= anvil<release>), first_release, public, schema_version, snapshot_id, snapshot_name. An
# upsert: existing rows are updated, never deleted. See docs/release_table.md.
#
# The sheet is read as the ops Sheets service account (google-sheets-sa@ops-team-metrics), whose key is
# in Secret Manager (sheets_sa_secret); the sheet must be shared with it. The runtime identity (the
# submitter's pet service account) must be able to ACCESS that secret and WRITE the workspace's data
# tables. The task fails (no outputs) if the sheet can't be read, the release has
# no rows, or a selected row has no/duplicate Snapshot UUID; the full log is on the task's stderr.

workflow LoadReleaseTable {
    input {
        Int release
        String sheet = "1yYiB3TrX0wvLCHvtWY1GTZZcAf5MmMREgn52OKCHsqs"
        String worksheet = "AnVIL Prod"
        String sheets_sa_secret = "projects/ops-team-metrics/secrets/sheets_sa/versions/latest"
        String billing_project = "anvil-developer-work"
        String workspace_name = "anvil_release_qc"
        Boolean dry_run = false
        String docker = "us-central1-docker.pkg.dev/operations-portal-427515/anvil-qc/anvil-release-qc:0.4.0"
    }

    call load_release_table {
        input:
            release = release,
            sheet = sheet,
            worksheet = worksheet,
            sheets_sa_secret = sheets_sa_secret,
            billing_project = billing_project,
            workspace_name = workspace_name,
            dry_run = dry_run,
            docker = docker
    }

    output {
        File release_table_log = load_release_table.release_table_log
    }

    parameter_meta {
        release: "AnVIL release number, e.g. 16 loads the rows with Anvil16 = 1 into table anvil16_qc."
        sheet: "Release-tracking Google Sheet (spreadsheet id or URL). Default: the AnVIL release tracking sheet."
        worksheet: "Tab of the sheet to read. Default AnVIL Prod."
        sheets_sa_secret: "Secret Manager secret version with the key of the service account that reads the sheet. Default: the ops Sheets service account (google-sheets-sa@ops-team-metrics)."
        billing_project: "Terra billing project (namespace) of the workspace to load the table into. Default anvil-developer-work."
        workspace_name: "Terra workspace to load the table into. Default anvil_release_qc."
        dry_run: "Read the sheet and log the rows; upload nothing."
        docker: "anvil-release-qc image reference, e.g. <registry>/anvil-release-qc:<tag>."
    }
}

task load_release_table {
    input {
        Int release
        String sheet
        String worksheet
        String sheets_sa_secret
        String billing_project
        String workspace_name
        Boolean dry_run
        String docker
    }

    command <<<
        set -euo pipefail

        set +e
        anvil-release-qc load-release-table \
            --release ~{release} \
            --sheet "~{sheet}" \
            --worksheet "~{worksheet}" \
            --sheets-sa-secret "~{sheets_sa_secret}" \
            --billing-project "~{billing_project}" \
            --workspace-name "~{workspace_name}" \
            ~{true="--dry-run" false="" dry_run} \
            2> detailed_log.txt
        rc=$?
        set -e

        # Surface the full log in the Cromwell task stderr (with the pyops logs), then fail the task
        # if the load failed.
        cat detailed_log.txt >&2
        exit "$rc"
    >>>

    runtime {
        docker: docker
        cpu: 1
        memory: "2 GB"
        disks: "local-disk 10 HDD"
    }

    output {
        File release_table_log = "detailed_log.txt"
    }
}
