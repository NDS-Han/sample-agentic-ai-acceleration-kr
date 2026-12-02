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
_POOL_ID_RE = re.compile(r"^([a-z0-9-]+)_([A-Za-z0-9]+)$")
_ISSUER_PREFIXES = ("cognito-idp.", "issuer-cognito-idp.")
_ISSUER_SUFFIXES = (".amazonaws.com", ".amazonaws.com.cn")


@dataclass(frozen=True)
class AicmActivation:
    requested: bool
    enabled: bool
    reason: str = ""
    provider: str = ""


def _cognito_issuer_parts(issuer_url: str) -> tuple[str, str] | None:
    """Return ``(region, pool_id)`` for an exact Cognito user-pool issuer.

    AWS documents both the original
    ``https://cognito-idp.<region>.amazonaws.com/<pool-id>`` form and the
    updated ``https://issuer-cognito-idp.<region>.amazonaws.com/<pool-id>``
    form (``.amazonaws.com.cn`` in China). The endpoint region must be the
    pool-id prefix. Explicit ports, credentials, extra path segments, query
    strings and fragments are rejected rather than treated as "close enough".
    This parser deliberately validates the issuer URL itself, not a provider
    label substring.
    """
    try:
        u = urlparse((issuer_url or "").strip())
        explicit_port = u.port
    except ValueError:
        return None
    if (u.scheme != "https" or "@" in u.netloc
            or explicit_port is not None or u.query or u.fragment):
        return None
    host = (u.hostname or "").lower()
    region = ""
    for prefix in _ISSUER_PREFIXES:
        for suffix in _ISSUER_SUFFIXES:
            if host.startswith(prefix) and host.endswith(suffix):
                region = host[len(prefix):-len(suffix)]
                break
        if region:
            break
    if not region or "." in region:
        return None
    if not u.path.startswith("/") or u.path.count("/") != 1:
        return None
    pool_id = u.path[1:]
    m = _POOL_ID_RE.fullmatch(pool_id)
    if not m or m.group(1) != region:
        return None
    return region, pool_id


def _cognito_pool_from_issuer(issuer_url: str) -> str:
    parts = _cognito_issuer_parts(issuer_url)
    return parts[1] if parts else ""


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
    app_env = (getattr(s, "APP_ENV", "") or "").strip().lower()
    if app_env in {"dev", "development"}:
        reasons.append("APP_ENV=dev/development cannot enable AICM; use an internal staging/prod deployment")
    issuer = getattr(s, "OIDC_ISSUER_URL", "") or ""
    issuer_parts = _cognito_issuer_parts(issuer)
    if issuer_parts is None:
        reasons.append(
            "OIDC_ISSUER_URL is not a valid Cognito user-pool issuer "
            "(expected https://cognito-idp.<region>.amazonaws.com/<pool-id> or "
            "https://issuer-cognito-idp.<region>.amazonaws.com/<pool-id>)"
        )
    configured_pool = (getattr(s, "COGNITO_USER_POOL_ID", "") or "").strip()
    if not configured_pool:
        reasons.append("COGNITO_USER_POOL_ID is required for Cognito sync in stage 3")
    elif issuer_parts and configured_pool != issuer_parts[1]:
        reasons.append(
            "COGNITO_USER_POOL_ID does not match the pool in OIDC_ISSUER_URL"
        )
    configured_region = (getattr(s, "COGNITO_REGION", "") or "").strip()
    if not configured_region:
        reasons.append("COGNITO_REGION is required for Cognito sync in stage 3")
    elif issuer_parts and configured_region != issuer_parts[0]:
        reasons.append(
            "COGNITO_REGION does not match the issuer endpoint region for the validated pool"
        )
    if not (getattr(s, "OIDC_AUDIENCE", "") or "").strip():
        reasons.append("OIDC_AUDIENCE is required for stage 3 (the SAML login app client id)")
    if ((getattr(s, "OIDC_GROUPS_CLAIM", "") or "") != "cognito:groups"
            and not getattr(s, "AICM_TEST_ATTRIBUTE_GROUPS", False)):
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
        "COGNITO_FEDERATED_PROVIDER_NAME, a Cognito OIDC_ISSUER_URL whose pool matches "
        "COGNITO_USER_POOL_ID/COGNITO_REGION, OIDC_AUDIENCE, and "
        "OIDC_GROUPS_CLAIM=cognito:groups in a non-dev environment; verify the "
        "provider/client and a real ADFS login operationally."
    )
