"""ade-qc's Azul token rule: required for controlled-access snapshots, optional for open-access ones."""

from pathlib import Path

import pytest

from anvil_release_qc import pipeline
from anvil_release_qc.azul_auth import AzulTokenError
from anvil_release_qc.safety import SafetyError

URI = "gs://bucket/azul_token/op.txt"


@pytest.fixture
def setup():
    return pipeline._RunSetup(
        tier=object(),
        creds=object(),
        google_token=lambda: "t",
        log_file=Path("log"),
        identity="op@example.org",
    )


def _stub(monkeypatch, *, stored, validate_error=None):
    monkeypatch.setattr(pipeline, "azul_token_uri", lambda identity, bucket: URI)
    monkeypatch.setattr(pipeline, "read_azul_token", lambda creds, uri: stored)
    monkeypatch.setattr(pipeline, "expected_client_id", lambda tier: "azul-client")

    def validate(token, *, expected_azp, min_remaining_seconds):
        if validate_error:
            raise AzulTokenError(validate_error)
        return {"email": "op@example.org", "expires_in": 3000}

    monkeypatch.setattr(pipeline, "validate_azul_token", validate)


def _token(setup, controlled):
    return pipeline._azul_token_for_run(
        setup, "bucket", "snap-1", "GRU" if controlled else "NRES", controlled
    )


@pytest.mark.parametrize("controlled", [False, True])
def test_valid_token_is_used(monkeypatch, setup, controlled):
    _stub(monkeypatch, stored="tok")
    assert _token(setup, controlled) == "tok"


def test_open_access_ignores_expiring_token(monkeypatch, setup):
    # A token left in the bucket from an earlier azul-login must not stop an open-access run.
    _stub(monkeypatch, stored="tok", validate_error="Azul token expires in 120s (need > 600s).")
    assert _token(setup, controlled=False) is None


def test_open_access_ignores_unreadable_token(monkeypatch, setup):
    _stub(monkeypatch, stored="tok")

    def unreadable(creds, uri):
        raise AzulTokenError("Could not read the Azul token")

    monkeypatch.setattr(pipeline, "read_azul_token", unreadable)
    assert _token(setup, controlled=False) is None


def test_open_access_without_token_is_anonymous(monkeypatch, setup):
    _stub(monkeypatch, stored=None)
    assert _token(setup, controlled=False) is None


def test_controlled_access_rejects_expiring_token(monkeypatch, setup):
    _stub(monkeypatch, stored="tok", validate_error="Azul token expires in 120s (need > 600s).")
    with pytest.raises(AzulTokenError):
        _token(setup, controlled=True)


def test_controlled_access_requires_a_token(monkeypatch, setup):
    _stub(monkeypatch, stored=None)
    with pytest.raises(SafetyError, match="controlled-access"):
        _token(setup, controlled=True)
