# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""Derive email verification from the configured SAML provider's directory Mail."""

import hashlib
import os
import re


VERIFICATION_CLAIM = "urn:awsome-ai-gateway:cognito:email-verified"


def email_hash(email):
    return hashlib.sha256(email.strip().casefold().encode()).hexdigest()


def handler(event, context):
    request = event.get("request", {})
    if (
        event.get("triggerSource") != "InboundFederation_ExternalProvider"
        or event.get("userPoolId") != os.environ["USER_POOL_ID"]
        or request.get("providerType") != "SAML"
        or request.get("providerName") != os.environ["SAML_PROVIDER"]
    ):
        return event

    saml = request.get("attributes", {}).get("samlResponse", {})
    if not isinstance(saml, dict):
        return event
    email = saml.get(os.environ["SAML_MAIL_CLAIM"])
    if (
        not isinstance(email, str)
        or len(email) > 320
        or not email.isprintable()
        or not re.fullmatch(r"[^@\s,\[\]]+@[^@\s,\[\]]+", email)
        or email_hash(email) in os.environ.get("EXCLUDED_EMAIL_HASHES", "").split(",")
    ):
        if VERIFICATION_CLAIM in saml:
            event.setdefault("response", {})["userAttributesToMap"] = {
                key: value for key, value in saml.items() if key != VERIFICATION_CLAIM
            }
        return event

    # Cognito applies the IdP attribute mapping after this hook. Keep the
    # signed assertion attributes, including the group claim, under their keys.
    event.setdefault("response", {})["userAttributesToMap"] = {
        **saml, VERIFICATION_CLAIM: "true",
    }
    return event
