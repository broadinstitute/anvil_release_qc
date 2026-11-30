"""Tests for Terra-user resolution (anvil_release_qc.auth): Sam-resolved, logged; no network."""

import pytest
import requests

from anvil_release_qc import auth
from anvil_release_qc.auth import resolve_tier_identity, terra_user_email
from anvil_release_qc.config import ResolvedTier

_HUMAN = "sa-user@broadinstitute.org"
_PET = "pet-123@terra-abc.iam.gserviceaccount.com"


def _tier():
    return ResolvedTier(
        name="prod",
        adc_credentials_file=None,
        terra_billing_project="b",
        billing_google_project_id="terra-x",
        azul_token_file=None,
        service_urls={"sam": "https://sam.example/"},
    )


class _FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")

    def json(self):
        return self._payload


class _FakeSam:
    """Stand-in for the toolkit Terra returned by make_sam; get_user_info replays one outcome."""

    def __init__(self, outcome):
        self._outcome = outcome

    def get_user_info(self):
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return _FakeResp(self._outcome)


def _patch_sam(monkeypatch, outcome):
    monkeypatch.setattr(auth, "make_sam", lambda tier, token_provider, timeout=60: _FakeSam(outcome))


def _patch_guard(monkeypatch, *, sam_email, adc_email=_PET):
    monkeypatch.setattr(auth, "bearer_token", lambda creds: "tok")  # no real cred refresh
    monkeypatch.setattr(auth, "active_identity_email", lambda creds: adc_email)  # raw ADC (pet SA)
    _patch_sam(monkeypatch, {"email": sam_email})


# --- terra_user_email (Sam /api/users/v2/self via the toolkit) ---


def test_terra_user_email_resolves_via_sam(monkeypatch):
    _patch_sam(monkeypatch, {"email": _HUMAN})
    assert terra_user_email(object(), _tier()) == _HUMAN


def test_terra_user_email_missing_email_raises(monkeypatch):
    _patch_sam(monkeypatch, {})
    with pytest.raises(RuntimeError):
        terra_user_email(object(), _tier())


def test_terra_user_email_uses_the_tier_sam(monkeypatch):
    captured = {}

    def fake_make_sam(tier, token_provider, timeout=60):
        captured["tier"] = tier
        return _FakeSam({"email": _HUMAN})

    monkeypatch.setattr(auth, "make_sam", fake_make_sam)
    tier = _tier()
    assert terra_user_email(object(), tier) == _HUMAN
    assert captured["tier"] is tier


def test_terra_user_email_http_error_is_wrapped(monkeypatch):
    # A Sam HTTP error (e.g. 404 for an unregistered user) becomes a clear RuntimeError mentioning Sam,
    # not a bare requests.HTTPError.
    _patch_sam(monkeypatch, requests.HTTPError("404 error"))
    with pytest.raises(RuntimeError, match="Sam"):
        terra_user_email(object(), _tier())


# --- resolve_tier_identity ---


def test_resolve_identity_maps_pet_sa_to_terra_user(monkeypatch, caplog):
    # In Terra the ADC is a pet SA; Sam maps it to the human Terra user, and both are logged.
    _patch_guard(monkeypatch, sam_email=_HUMAN, adc_email=_PET)
    with caplog.at_level("INFO", logger="anvil_release_qc"):
        assert resolve_tier_identity(object(), _tier()) == _HUMAN
    assert _HUMAN in caplog.text and _PET in caplog.text


def test_resolve_identity_has_no_allowlist(monkeypatch):
    # Any registered Terra user may run; access is enforced by Terra/TDR/Azul, not by this tool.
    _patch_guard(monkeypatch, sam_email="anyone@broadinstitute.org", adc_email=_PET)
    assert resolve_tier_identity(object(), _tier()) == "anyone@broadinstitute.org"


def test_resolve_identity_fails_when_sam_cannot_resolve(monkeypatch):
    # Credentials that are not a registered Terra user on this tier (e.g. wrong tier) still fail fast.
    monkeypatch.setattr(auth, "bearer_token", lambda creds: "tok")
    monkeypatch.setattr(auth, "active_identity_email", lambda creds: _PET)
    _patch_sam(monkeypatch, requests.HTTPError("401 error"))
    with pytest.raises(RuntimeError, match="Sam"):
        resolve_tier_identity(object(), _tier())


def test_resolve_identity_audit_lookup_is_best_effort(monkeypatch):
    # The raw-ADC (audit-only) lookup failing must NOT block an otherwise-valid run.
    def boom(creds):
        raise RuntimeError("userinfo unavailable")

    monkeypatch.setattr(auth, "bearer_token", lambda creds: "tok")
    monkeypatch.setattr(auth, "active_identity_email", boom)
    _patch_sam(monkeypatch, {"email": _HUMAN})
    assert resolve_tier_identity(object(), _tier()) == _HUMAN
