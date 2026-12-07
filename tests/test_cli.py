"""CLI wiring tests (Typer) — flags plumb through to the pipeline functions (pipeline is mocked)."""

import logging

import pytest
from typer.testing import CliRunner

from anvil_release_qc import cli
from anvil_release_qc.azul_auth import AzulReindexingError
from anvil_release_qc.logging_setup import LOGGER_NAME

runner = CliRunner()


def _capture(monkeypatch, attr, result):
    """Replace ``cli.<attr>`` with a stub that records its kwargs and returns ``result``."""
    captured: dict = {}

    def fake(**kwargs):
        captured.update(kwargs)
        return result

    monkeypatch.setattr(cli, attr, fake)
    return captured


def test_tdr_qc_verify_auth_flag_plumbs_through(monkeypatch):
    captured = _capture(monkeypatch, "run_tdr_qc", {"verify_auth": True})
    res = runner.invoke(cli.app, ["tdr-qc", "-s", "snap-1", "--tier", "prod", "--verify-auth"])
    assert res.exit_code == 0  # verify-auth result has no qc_passed -> clean exit
    assert captured["verify_auth"] is True
    assert captured["snapshot_id"] == "snap-1"


def test_tdr_qc_verify_auth_defaults_false(monkeypatch):
    captured = _capture(monkeypatch, "run_tdr_qc", {"qc_passed": True})
    res = runner.invoke(cli.app, ["tdr-qc", "-s", "snap-1"])
    assert res.exit_code == 0
    assert captured["verify_auth"] is False


def test_ade_qc_verify_auth_flag_plumbs_through(monkeypatch):
    captured = _capture(monkeypatch, "run_ade_qc", {"verify_auth": True})
    res = runner.invoke(cli.app, ["ade-qc", "-s", "snap-1", "--verify-auth"])
    assert res.exit_code == 0
    assert captured["verify_auth"] is True


def test_ade_qc_verify_auth_defaults_false(monkeypatch):
    captured = _capture(monkeypatch, "run_ade_qc", {"qc_passed": True})
    res = runner.invoke(cli.app, ["ade-qc", "-s", "snap-1"])
    assert res.exit_code == 0
    assert captured["verify_auth"] is False


def test_ade_qc_reindexing_exits_2(monkeypatch):
    def boom(**_kwargs):  # Azul (re)indexing detected in the pipeline preflight
        raise AzulReindexingError("Azul is (re)indexing (unindexed_bundles=5)")

    monkeypatch.setattr(cli, "run_ade_qc", boom)
    res = runner.invoke(cli.app, ["ade-qc", "-s", "snap-1"])
    assert res.exit_code == 2  # a retryable "cannot run now" abort, not a QC verdict


def test_billing_flags_plumb_through(monkeypatch):
    for cmd, attr in (("ade-qc", "run_ade_qc"), ("tdr-qc", "run_tdr_qc")):
        captured = _capture(monkeypatch, attr, {"qc_passed": True})
        res = runner.invoke(
            cli.app,
            [cmd, "-s", "snap-1", "--billing-project", "bp", "--billing-google-project-id", "gp"],
        )
        assert res.exit_code == 0, res.output
        assert captured["terra_billing_project"] == "bp"
        assert captured["billing_google_project_id"] == "gp"
        assert captured["config_path"] is None  # no config file unless --config is given


def test_billing_flags_default_to_none(monkeypatch):
    # Unset flags pass None so the pipeline falls back to config / built-in prod defaults.
    captured = _capture(monkeypatch, "run_tdr_qc", {"qc_passed": True})
    assert runner.invoke(cli.app, ["tdr-qc", "-s", "snap-1"]).exit_code == 0
    assert captured["terra_billing_project"] is None
    assert captured["billing_google_project_id"] is None


def test_ade_qc_azul_token_bucket_defaults_and_overrides(monkeypatch):
    from anvil_release_qc.azul_auth import DEFAULT_AZUL_TOKEN_BUCKET

    captured = _capture(monkeypatch, "run_ade_qc", {"qc_passed": True})
    assert runner.invoke(cli.app, ["ade-qc", "-s", "snap-1"]).exit_code == 0
    assert (
        captured["azul_token_bucket"]
        == DEFAULT_AZUL_TOKEN_BUCKET
        == ("fc-secure-886bea29-8c4e-4568-920a-a8cfee18e659")
    )
    res = runner.invoke(cli.app, ["ade-qc", "-s", "snap-1", "--azul-token-bucket", "my-bkt"])
    assert res.exit_code == 0
    assert captured["azul_token_bucket"] == "my-bkt"


def test_ade_qc_unusable_azul_token_exits_2(monkeypatch):
    # An unreadable / expired token is a "cannot run now" abort (exit 2), not a QC failure (exit 1).
    from anvil_release_qc.azul_auth import AzulTokenError

    def boom(**kwargs):
        raise AzulTokenError("Azul token expires in 60s (need > 600s).")

    monkeypatch.setattr(cli, "run_ade_qc", boom)
    res = runner.invoke(cli.app, ["ade-qc", "-s", "snap-1"])
    assert res.exit_code == 2


# --- exit codes: 1 = QC verdict FAIL only; 2 = stopped before running; 3 = started, did not finish ---


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture
def pkg_log():
    handler = _ListHandler()
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(handler)
    yield handler.messages
    logger.removeHandler(handler)


def test_qc_failure_exits_1(monkeypatch):
    _capture(monkeypatch, "run_ade_qc", {"qc_passed": False})
    assert runner.invoke(cli.app, ["ade-qc", "-s", "snap-1"]).exit_code == 1


@pytest.mark.parametrize(("cmd", "attr"), [("ade-qc", "run_ade_qc"), ("tdr-qc", "run_tdr_qc")])
def test_import_failure_exits_3_not_1(monkeypatch, pkg_log, cmd, attr):
    def boom(**_kwargs):  # e.g. wait_for_import on an import job in status 'Error'
        raise RuntimeError("Import job j-1 failed with status 'Error'")

    monkeypatch.setattr(cli, attr, boom)
    res = runner.invoke(cli.app, [cmd, "-s", "snap-1"])
    assert res.exit_code == 3  # no QC verdict -- must not look like a QC failure (1)
    report = [m for m in pkg_log if m.startswith("QC report:")]
    assert report == [
        "QC report:\nOverall QC — DID NOT FINISH (exit 3): "
        "RuntimeError: Import job j-1 failed with status 'Error'"
    ]
    assert any("Traceback" in m for m in pkg_log)  # kept in the detailed log for triage


def test_import_timeout_exits_3(monkeypatch):
    def boom(**_kwargs):
        raise TimeoutError("Import job j-1 did not finish within 7200s.")

    monkeypatch.setattr(cli, "run_tdr_qc", boom)
    assert runner.invoke(cli.app, ["tdr-qc", "-s", "snap-1"]).exit_code == 3


def test_not_run_writes_a_report_line(monkeypatch, pkg_log):
    def boom(**_kwargs):
        raise AzulReindexingError("Azul is (re)indexing (unindexed_bundles=5)")

    monkeypatch.setattr(cli, "run_ade_qc", boom)
    assert runner.invoke(cli.app, ["ade-qc", "-s", "snap-1"]).exit_code == 2
    assert (
        "QC report:\nOverall QC — NOT RUN (exit 2): "
        "AzulReindexingError: Azul is (re)indexing (unindexed_bundles=5)"
    ) in pkg_log
    assert not any("Traceback" in m for m in pkg_log)


def test_did_not_finish_redacts_signed_urls(monkeypatch, pkg_log):
    def boom(**_kwargs):
        raise RuntimeError("failed: https://b.s3.amazonaws.com/x.pfb?X-Amz-Signature=SECRETSIG&a=1")

    monkeypatch.setattr(cli, "run_ade_qc", boom)
    res = runner.invoke(cli.app, ["ade-qc", "-s", "snap-1"])
    assert res.exit_code == 3
    assert not any("SECRETSIG" in m for m in pkg_log)
    assert "SECRETSIG" not in res.output
