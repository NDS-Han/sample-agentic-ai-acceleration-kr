# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""AICM stage-3 activation gate — one effective decision for all consumers.

``AICM_API_ENABLED=true`` is only operator intent. The mirror is enabled solely
when the surrounding Cognito/ADFS shape is coherent: a named SAML provider,
a Cognito issuer, and pool-group authority (``cognito:groups``). Invalid or
stale manual env therefore fails closed for AICM without taking ordinary
admin-api routes down. No AWS call is made here; live provider/client proof is
an operational gate, not a per-request dependency.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from app.core.config import get_settings

_IDP_NAME_RE = re.compile(r"^[\w][\w.\-]{0,127}$")
_POOL_ID_RE = re.compile(
    r"^[a-z]{2}(?:-gov|-iso|-isob)?-[a-z]+-\d+_[A-Za-z0-9]+$"
)


@dataclass(frozen=True)
class AicmActivation:
    requested: bool
    enabled: bool
    reason: str = ""
    provider: str = ""


def _cognito_pool_from_issuer(issuer_url: str) -> str:
    """Return the pool id encoded in a Cognito issuer URL, or "".

    Cognito issuers are exactly ``https://cognito-idp.<region>.amazonaws.com/<pool-id>``
    (``.amazonaws.com.cn`` in China). Path suffixes, query strings, userinfo and
    non-HTTPS forms are rejected rather than treated as "close enough".
    """
    try:
        u = urlparse((issuer_url or "").strip())
    except ValueError:
        return ""
    if u.scheme != "https" or u.username or u.password or u.query or u.fragment:
        return ""
    host = (u.hostname or "").lower()
    if not (host.startswith("cognito-idp.") and (
            host.endswith(".amazonaws.com") or host.endswith(".amazonaws.com.cn"))):
        return ""
    path = u.path.strip("/")
    if not path or "/" in path:
        return ""
    return path if _POOL_ID_RE.fullmatch(path) else ""


def evaluate_aicm_activation(settings=None) -> AicmActivation:
    s = settings or get_settings()
    requested = bool(getattr(s, "AICM_API_ENABLED", False))
    provider = (getattr(s, "COGNITO_FEDERATED_PROVIDER_NAME", "") or "").strip()
    if not requested:
        return AicmActivation(requested=False, enabled=False, provider=provider)

    reasons: list[str] = []
    if not provider:
        reasons.append("COGNITO_FEDERATED_PROVIDER_NAME is blank")
    elif provider == "COGNITO" or not _IDP_NAME_RE.fullmatch(provider):
        reasons.append(
            "COGNITO_FEDERATED_PROVIDER_NAME must name a SAML provider, not native COGNITO"
        )
    issuer = getattr(s, "OIDC_ISSUER_URL", "") or ""
    issuer_pool = _cognito_pool_from_issuer(issuer)
    if not issuer_pool:
        reasons.append("OIDC_ISSUER_URL is not a valid Cognito user-pool issuer")
    configured_pool = (getattr(s, "COGNITO_USER_POOL_ID", "") or "").strip()
    if issuer_pool and configured_pool and configured_pool != issuer_pool:
        reasons.append(
            "COGNITO_USER_POOL_ID does not match the pool in OIDC_ISSUER_URL"
        )
    if (getattr(s, "OIDC_GROUPS_CLAIM", "") or "") != "cognito:groups":
        reasons.append("OIDC_GROUPS_CLAIM must be cognito:groups for stage-3 pool-group authority")

    if reasons:
        return AicmActivation(
            requested=True,
            enabled=False,
            reason="; ".join(reasons),
            provider=provider,
        )
    return AicmActivation(requested=True, enabled=True, provider=provider)


def aicm_api_enabled(settings=None) -> bool:
    return evaluate_aicm_activation(settings).enabled


def activation_action_hint() -> str:
    return (
        "Set AICM_API_ENABLED=false, or configure all of "
        "COGNITO_FEDERATED_PROVIDER_NAME, a Cognito OIDC_ISSUER_URL, and "
        "OIDC_GROUPS_CLAIM=cognito:groups; verify the provider/client and a real ADFS login operationally."
    )
