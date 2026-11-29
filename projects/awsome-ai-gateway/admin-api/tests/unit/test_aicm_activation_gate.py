# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""Central AICM activation gate — fail closed on stale/manual flag-only intent."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import Request

from app.core.aicm_activation import evaluate_aicm_activation

POOL = "ap-northeast-2_TestPool1"
ISSUER = f"https://cognito-idp.ap-northeast-2.amazonaws.com/{POOL}"


def _settings(**over):
    base = {
        "AICM_API_ENABLED": True,
        "COGNITO_FEDERATED_PROVIDER_NAME": "corp-adfs",
        "OIDC_ISSUER_URL": ISSUER,
        "OIDC_GROUPS_CLAIM": "cognito:groups",
        "COGNITO_USER_POOL_ID": POOL,
    }
    base.update(over)
    return SimpleNamespace(**base)


def test_valid_stage3_settings_enable_aicm():
    a = evaluate_aicm_activation(_settings())
    assert (a.requested, a.enabled, a.provider, a.reason) == (True, True, "corp-adfs", "")


def test_flag_off_is_cleanly_disabled():
    a = evaluate_aicm_activation(_settings(AICM_API_ENABLED=False, COGNITO_FEDERATED_PROVIDER_NAME=""))
    assert (a.requested, a.enabled, a.reason) == (False, False, "")


@pytest.mark.parametrize("over, needle", [
    ({"COGNITO_FEDERATED_PROVIDER_NAME": ""}, "blank"),
    ({"COGNITO_FEDERATED_PROVIDER_NAME": "COGNITO"}, "not native COGNITO"),
    ({"COGNITO_FEDERATED_PROVIDER_NAME": "bad host"}, "not native COGNITO"),
    ({"OIDC_ISSUER_URL": "https://issuer.example.com/pool"}, "valid Cognito"),
    ({"OIDC_ISSUER_URL": ISSUER + "/oauth2"}, "valid Cognito"),
    ({"OIDC_GROUPS_CLAIM": "custom:groups"}, "cognito:groups"),
    ({"COGNITO_USER_POOL_ID": "ap-northeast-2_OtherPool"}, "does not match"),
])
def test_invalid_requested_activation_fails_closed(over, needle):
    a = evaluate_aicm_activation(_settings(**over))
    assert a.requested is True
    assert a.enabled is False
    assert needle in a.reason


async def test_cached_integration_principal_is_rejected_while_disabled(monkeypatch):
    from app.core import integration_auth

    monkeypatch.setattr(integration_auth, "aicm_api_enabled", lambda: False)
    req = Request({"type": "http", "method": "GET", "path": "/x", "headers": []})
    req.state.integration_principal = object()  # stale cache shape irrelevant — must not be trusted
    with pytest.raises(Exception) as ei:
        await integration_auth.authenticate_mirror_actor(req)
    assert getattr(ei.value, "status_code", None) == 401


def test_startup_rejects_flag_only_override_but_app_remains_available(monkeypatch):
    from app.core.config import get_settings
    from app.main import create_app

    s = get_settings()
    monkeypatch.setattr(s, "AICM_API_ENABLED", True)
    monkeypatch.setattr(s, "COGNITO_FEDERATED_PROVIDER_NAME", "")
    monkeypatch.setattr(s, "OIDC_ISSUER_URL", "")
    monkeypatch.setattr(s, "OIDC_GROUPS_CLAIM", "groups")
    app = create_app()
    assert not [p for p in app.openapi()["paths"] if p.startswith("/aicm")]
    assert "/admin/service-tokens" in app.openapi()["paths"]
