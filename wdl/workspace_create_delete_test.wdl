version 1.0

# Workspace-creation limits test (POD-3437): create N empty Terra workspaces concurrently, delete each as
# soon as it exists, and record how long each create and delete took.
#
# ONE input: number_of_workspaces. One task is scattered that wide; shard i (1-based) creates
# Test_Workspace_01, Test_Workspace_02, ... (zero-padded to >= 2 digits), deletes it, and reports its name
# plus create/delete durations in seconds. Uses the prod tier and the default prod billing project
# (anvil-developer-work); the workspaces live only for the duration of the shard. Names are fixed, so
# don't run two submissions at once (a second would hit 409 name-exists).
#
# Outputs are arrays, one element per workspace (index-aligned), mapped into the workspace data table by
# workspace_create_delete_test.outputs.json. A failed create/delete is recorded (name + error text) and
# fails that shard AFTER its outputs are written.

workflow WorkspaceCreateDeleteTest {
    input {
        Int number_of_workspaces
    }

    String docker = "us-central1-docker.pkg.dev/operations-portal-427515/anvil-qc/anvil-release-qc:0.5.0"

    scatter (workspace_number in range(number_of_workspaces)) {
        call create_and_delete_workspace {
            input:
                workspace_index = workspace_number + 1,
                total_workspaces = number_of_workspaces,
                docker = docker
        }
    }

    output {
        Array[String] workspace_names = create_and_delete_workspace.workspace_name
        Array[Float] create_seconds = create_and_delete_workspace.create_seconds
        Array[Float] delete_seconds = create_and_delete_workspace.delete_seconds
    }

    parameter_meta {
        number_of_workspaces: "How many workspaces to create (and delete), concurrently. 10 -> Test_Workspace_01 .. Test_Workspace_10."
    }
}

task create_and_delete_workspace {
    input {
        Int workspace_index
        Int total_workspaces
        String docker
    }

    command <<<
        set -uo pipefail

        set +e
        anvil-release-qc workspace-create-delete \
            --index ~{workspace_index} \
            --total ~{total_workspaces} \
            --tier prod \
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
