# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""Derive email verification from the configured SAML provider's directory Mail.

This trigger runs inside the authentication path: any exception it raises
fails the user's sign-in entirely. It must therefore never throw — unexpected
input or internal errors are logged and the event is returned unchanged
(fail-open for authentication; verification simply does not happen).
"""

import hashlib
import json
import os
import re


VERIFICATION_CLAIM = "urn:awsome-ai-gateway:cognito:email-verified"


def email_hash(email):
    return hashlib.sha256(email.strip().casefold().encode()).hexdigest()


def _process(event):
    request = event.get("request") or {}
    if (
        event.get("triggerSource") != "InboundFederation_ExternalProvider"
        or event.get("userPoolId") != os.environ["USER_POOL_ID"]
        or request.get("providerType") != "SAML"
        or request.get("providerName") != os.environ["SAML_PROVIDER"]
    ):
        return event

    attributes = request.get("attributes") or {}
    saml = attributes.get("samlResponse") if isinstance(attributes, dict) else None
    if not isinstance(saml, dict):
        print(json.dumps({"saml_email_skip": "samlResponse not a dict",
                          "attributes_type": type(attributes).__name__}))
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
            response = event.get("response") or {}
            event["response"] = response
            response["userAttributesToMap"] = {
                key: value for key, value in saml.items() if key != VERIFICATION_CLAIM
            }
        return event

    # Cognito applies the IdP attribute mapping after this hook. Keep the
    # signed assertion attributes, including the group claim, under their keys.
    # Cognito sends "response": null — setdefault would return the None it finds.
    response = event.get("response") or {}
    event["response"] = response
    response["userAttributesToMap"] = {
        **saml, VERIFICATION_CLAIM: "true",
    }
    return event


def handler(event, context):
    try:
        print(json.dumps({"inbound_federation_event": event}, default=str))
        return _process(event)
    except Exception as exc:  # never block authentication
        print(json.dumps({
            "saml_email_handler_error": str(exc),
            "error_type": type(exc).__name__,
        }))
        return event
