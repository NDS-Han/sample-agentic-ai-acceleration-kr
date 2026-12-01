# SAML Email Auto-Verification (Inbound Federation)

For EKS deployments: automatically marks email addresses as verified in Cognito
for users signing in through a trusted SAML IdP. No AD FS-side work is required —
everything happens inside AWS.

## Why it is needed

Cognito leaves `email_verified` as `false` for users federated via SAML. Worse:
if `email` is mapped but `email_verified` is not, **every sign-in resets it to
false**, so manual fixes via console/API never survive the next login.

Why verification state matters:

- the admin-ui stops showing the unverified-email badge
- `oidc.admin_emails` role matching requires verified email as a trust precondition
- it formally expresses that the directory (AD) is authoritative for these addresses

### Why a Lambda — evaluation of alternatives

| Approach | Feasibility |
|---|---|
| Cognito attribute mapping alone | **Impossible** — mapping only copies assertion claim values; it cannot manufacture the constant `"true"` |
| Cognito settings / console / API edits | **Pointless** — reset to false on the next SAML sign-in |
| AD FS static claim (`=> issue(Value="true")`) | Possible, but requires AD team change work |
| Reusing `primary:"true"` from `identities` | Impossible — Cognito generates that value after federation; it is not a mapping source |
| **Inbound Federation Lambda** | **Works — zero AD FS work, completes entirely in AWS** |

## How it works

```
User signs in via SAML
  → Cognito validates the AD FS assertion
  → InboundFederation Lambda trigger fires
      · bail out unchanged unless pool/provider match configuration
      · validate the directory Mail claim format
      · skip addresses on the duplicate-exclusion list
      · inject synthetic claim: urn:awsome-ai-gateway:cognito:email-verified = "true"
  → Cognito applies attribute mapping: email_verified ← synthetic claim
  → profile stores email_verified = true and keeps it across sign-ins
```

Original assertion attributes pass through unchanged, so existing mappings
such as `custom:groups` are unaffected.

### Duplicate-email exclusion

If the same email address exists on multiple Cognito profiles (e.g. a native
account plus a federated one), that address is excluded from auto-verification
to prevent account confusion. The exclusion list is rebuilt by scanning the
pool **at deploy time**; the apply output shows the count (`N duplicate
addresses excluded`). Clean up duplicates and re-deploy to lift the exclusion.

## Configuration

`deployment/gateway.yaml`:

```yaml
infra:
  cognito_saml_trusted_email_provider: SSIR-SAML   # IdP name declared in infra.cognito_saml
```

- `./deploy apply` automatically: injects the `email_verified` mapping into
  tfvars → creates the Lambda via a CloudFormation stack → attaches the trigger
  to the user pool
- **Detach**: set the value to `""` and apply — only the trigger attachment is
  removed (already-verified profiles keep their stored state)
- When unset, nothing is created (disabled by default)

## Resource locations

| Item | Location |
|---|---|
| Lambda function | `gateway-saml-email-<user-pool-id>` (same region as the pool, python3.12, 3s timeout) |
| CloudFormation stack | same name as the function — manages function, IAM role, invoke permission |
| Handler source of truth | `docs/NDS/deploy/saml_email_handler.py` — embedded inline at apply time |
| Deploy logic | `docs/NDS/deploy/saml_email.py` (`saml_email.reconcile` in `eks_apply`) |

Code changes ship only through `./deploy apply`. Console edits are overwritten
by the next apply.

## Operations

### Checks

- `./deploy doctor` reports `saml-email-verify` — read-only convergence of the
  trigger attachment and the `email_verified` mapping
- `./deploy doctor --capture` cannot reverse-map this key — restore the
  declaration manually before adopting a capture as `gateway.yaml`. If dropped,
  the next apply strips the `email_verified` mapping and verification resets
  (capture prints a warning note)

### Failure impact — critical path

This Lambda sits on **every SAML sign-in**. If the function itself fails
(e.g. deleted, permissions removed), all SAML logins fail. Native Cognito
sign-ins are unaffected. The handler is dependency-free and makes no AWS API
calls, so the failure surface is effectively the Lambda platform itself.

### Known limitations

- The IAM role currently has no CloudWatch Logs permission, so the function
  writes no logs. Diagnose via the resulting `email_verified` values and the
  doctor check
- Verification is injected at sign-in time — existing sessions are unaffected
  until the next login

### Verification procedure (after deploy/change)

1. Sign in via SAML (the trigger fires for new and returning users alike)
2. Check the Cognito profile:
   `aws cognito-idp admin-get-user --user-pool-id <pool> --username <user>` —
   expect `email_verified = true`
3. Confirm the unverified badge is gone in the admin-ui user detail
