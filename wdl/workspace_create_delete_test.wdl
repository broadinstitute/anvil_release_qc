version 1.0

# Workspace-creation limits test (POD-3437): create N empty Terra workspaces concurrently, delete each as
# soon as it exists, and record how long each create and delete took.
#
# Inputs: number_of_workspaces and table_name (results workspace is optional, defaulting to the release-QC one). One task is scattered that wide; shard i (1-based) creates
# Test_Workspace_01, Test_Workspace_02, ... (zero-padded to >= 2 digits), deletes it, and reports its name
# plus create/delete durations in seconds. Uses the prod tier and the default prod billing project
# (anvil-developer-work); the workspaces live only for the duration of the shard. Names are fixed, so
# don't run two submissions at once (a second would hit 409 name-exists).
#
# Each shard upserts ONE ROW into table_name (in results_workspace_*) via pyops: row id = workspace name,
# plus create_seconds, delete_seconds (-1 = no delete), created, deleted, error. The array outputs below
# are kept as a convenience. A failed create/delete is recorded (name + error text) and
# fails that shard AFTER its outputs are written.

workflow WorkspaceCreateDeleteTest {
    input {
        Int number_of_workspaces
        String table_name
        # Workspace whose data table receives the results (defaults: the release-QC workspace).
        String results_workspace_namespace = "anvil-developer-work"
        String results_workspace_name = "anvil_release_qc"
    }

    String docker = "us-central1-docker.pkg.dev/operations-portal-427515/anvil-qc/anvil-release-qc:0.5.0"

    scatter (workspace_number in range(number_of_workspaces)) {
        call create_and_delete_workspace {
            input:
                workspace_index = workspace_number + 1,
                total_workspaces = number_of_workspaces,
                table_name = table_name,
                results_workspace_namespace = results_workspace_namespace,
                results_workspace_name = results_workspace_name,
                docker = docker
        }
    }

    output {
        Array[String] workspace_names = create_and_delete_workspace.workspace_name
        Array[Float] create_seconds = create_and_delete_workspace.create_seconds
        Array[Float] delete_seconds = create_and_delete_workspace.delete_seconds
    }

    parameter_meta {
        table_name: "Data table to write results to: one row per workspace (row id column <table_name>_id = workspace name; columns create_seconds, delete_seconds, created, deleted, error). Created if absent."
        results_workspace_namespace: "Namespace of the workspace that holds that table."
        results_workspace_name: "Name of the workspace that holds that table."
        number_of_workspaces: "How many workspaces to create (and delete), concurrently. 10 -> Test_Workspace_01 .. Test_Workspace_10."
    }
}

task create_and_delete_workspace {
    input {
        Int workspace_index
        Int total_workspaces
        String table_name
        String results_workspace_namespace
        String results_workspace_name
        String docker
    }

    command <<<
        set -uo pipefail

        set +e
        anvil-release-qc workspace-create-delete \
            --index ~{workspace_index} \
            --total ~{total_workspaces} \
            --tier prod \
            --table-name "~{table_name}" \
            --results-workspace-namespace "~{results_workspace_namespace}" \
            --results-workspace-name "~{results_workspace_name}" \
            --result-file result.json
        EXIT=$?
        set -e

        # Flatten result.json (written even when the create/delete failed) into one value per output.
        python3 - <<'PY'
import json
r = json.load(open("result.json"))
open("workspace_name.txt", "w").write(r["workspace_name"])
open("create_seconds.txt", "w").write(f'{r["create_seconds"]:.1f}')
# -1 = the delete never happened (create failed) or failed.
open("delete_seconds.txt", "w").write("-1" if r["delete_seconds"] is None else f'{r["delete_seconds"]:.1f}')
PY
        exit $EXIT
    >>>

    runtime {
        docker: docker
        cpu: 1
        memory: "2 GB"
        disks: "local-disk 10 HDD"
    }

    output {
        String workspace_name = read_string("workspace_name.txt")
        Float create_seconds = read_float("create_seconds.txt")
        Float delete_seconds = read_float("delete_seconds.txt")
    }
}
