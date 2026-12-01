import pytest
import requests

from anvil_release_qc.workspace_limits import limits_workspace_name, run_create_delete


class FakeWorkspace:
    billing_project = "ns"
    workspace_name = "Test_Workspace_01"

    def __init__(self, fail_create=False, fail_delete=False):
        self.calls, self.fail_create, self.fail_delete = [], fail_create, fail_delete

    def create_workspace(self, **kwargs):
        self.calls.append(("create", kwargs))
        if self.fail_create:
            raise requests.exceptions.HTTPError("409")

    def delete_workspace(self):
        self.calls.append(("delete", {}))
        if self.fail_delete:
            raise requests.exceptions.HTTPError("500")


def test_names_are_padded():
    assert limits_workspace_name(1, 10) == "Test_Workspace_01"
    assert limits_workspace_name(10, 10) == "Test_Workspace_10"
    assert limits_workspace_name(7, 120) == "Test_Workspace_007"
    with pytest.raises(ValueError):
        limits_workspace_name(11, 10)


def test_create_then_delete_timed():
    ws = FakeWorkspace()
    r = run_create_delete(ws)
    assert [c[0] for c in ws.calls] == ["create", "delete"]
    assert ws.calls[0][1]["direct_to_rawls"] is True
    assert r.created and r.deleted and not r.error and r.delete_seconds is not None


def test_failed_create_skips_delete():
    ws = FakeWorkspace(fail_create=True)
    r = run_create_delete(ws)
    assert [c[0] for c in ws.calls] == ["create"]
    assert not r.created and r.delete_seconds is None and "create failed" in r.error


def test_failed_delete_recorded():
    r = run_create_delete(FakeWorkspace(fail_delete=True))
    assert r.created and not r.deleted and "delete failed" in r.error
