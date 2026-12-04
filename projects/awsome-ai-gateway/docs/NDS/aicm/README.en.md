# AICM integration guide — `/aicm/v1`

[한국어](README.md) · **English**

[`aicm-v1-openapi.json`](aicm-v1-openapi.json) is the machine-readable API contract. The
[`aicm-client-contract.json`](aicm-client-contract.json) file lists the mirrored client operations. The surface is
mounted only when `AICM_API_ENABLED=true` **and** the centralized stage-3 activation checks are valid.

> **환경 결정(2026-11-26):** AICM 통합 시험은 내부(prod) 환경에서만 한다. dev 는 공개 환경이므로
> `admin-api: AICM_API_ENABLED=false` 를 영구적으로 유지한다. dev 에서는 플래그가 꺼진 상태(404/비마운트)만
> 검증하고, 어떤 검증 목적으로도 dev 에서 이 플래그를 켜지 않는다.

## Stage-3 activation and operational proof

### Test bridge — `aicm_test_attribute_groups` (temporary)

For SAML attribute-mode deployments (`groups_claim: custom:groups`) that only need AICM client API testing, declaring `features.aicm_test_attribute_groups: true` together with `aicm_adfs_provider` relaxes only the `cognito:groups` authority check of the stage-3 gate. Provider/issuer/pool/audience checks remain enforced and login team/role resolution is unaffected. In this mode AICM permission writes are not coherent with the gateway authority, so it is valid for read/budget contract testing only. Remove this knob and the `AICM_TEST_ATTRIBUTE_GROUPS` env when migrating to proper stage-3 pool-group authority.


The supported activation path is `features.aicm_adfs_provider: <provider-key>` in `gateway.yaml`. The key must exactly match an existing `infra.cognito_saml` ADFS/SAML provider; Cognito-native alone is not a valid AICM combination. The first implementation is EKS-only, requires internal administrator ingress, keeps public `dev` off by policy, and uses `cognito:groups` pool groups as the authorization authority.

Rendering derives `AICM_API_ENABLED` and `COGNITO_FEDERATED_PROVIDER_NAME` and pins the validated issuer pool/region into `COGNITO_USER_POOL_ID`/`COGNITO_REGION`; the disabled render explicitly emits `false` and an empty provider so stale lower-layer values do not survive Helm values merging. At runtime the mirror routes, scoped issuance, and integration authentication share one fail-closed activation decision. The issuer must use either official Cognito user-pool issuer form (`cognito-idp.<region>...` or `issuer-cognito-idp.<region>...`, including the China suffix where applicable), its endpoint region must match the pool-ID prefix, pool/region/audience must be coherent, pool groups must be the authority, and `APP_ENV=dev`/`development` cannot activate the feature. A manual flag-only or stale override does not mount AICM; ordinary admin-api remains available and startup emits one actionable diagnostic.

These settings are configuration evidence only, and provider selection does not perform account linking or profile migration. Operations must separately verify the named provider on the intended Cognito pool/client, complete a real ADFS login, test emergency native access and existing Virtual Key/CLI credentials, and handle duplicate native/federated identities manually. No per-request AWS lookup is added. For rollback, disable AICM before removing ADFS or changing group authority, verify scoped access is closed, then restore and test the stage-2 group mapping.

## Option A admin mirror

AICM only changes its gateway client base URL:

```text
apiBase = https://<gateway-host>/aicm/v1
```

The existing paths stay `/admin/...` underneath. Exactly the allowlisted contract endpoints in
`aicm-client-contract.json` are exposed as `/aicm/v1/admin/...`; no other admin path is mounted.
The mirror reuses the same handlers and schemas as `/admin`, so request bodies, response bodies,
status codes (including 204), error envelope, query parameters, and `x-request-id` propagation match.

Notable semantics:

- `[]` in allowed-clients/allowed-models means allow-all (the existing gateway semantics).
- `max_budget_usd` accepts up to four decimal places.
- Team budget `"unlimited"` is accepted for `PUT /admin/budgets/team/{team_id}`. It is stored as
  the maximum `NUMERIC(12,4)` cap (`99999999.9999`) so the gateway hot path is unchanged; in
  practice this unlocks team-level blocking. Do not use that literal as a normal cap.
- `PUT /admin/budgets/spent` is an absolute cumulative seed. Reconciliation treats successful
  `SEED_BUDGET_SPENT` audit deltas as expected ledger input, so a correct seed does not become a
  reconciliation mismatch.
- App-group budgets are **enforced**. The only valid app-group names are `claude-code` and
  `cowork`; each maps one-to-one to the same-named app. The effective app limit is
  `min(user per-app budget, user app-group budget)`, and a group budget alone is still enforced.
  `PUT` with `max_budget_usd: "0"` revokes/blocks that app. `DELETE` removes only the group limit,
  so an independent per-app budget applies again. Spend counters, reservations, user-total budgets,
  team rules, usage accounting, and reconciliation are unchanged.
- `GET /admin/budgets/summary/team/{team_id}/users?period=YYYY-MM&limit=10000` is the single-page
  team member summary endpoint.
- `POST /admin/service-tokens/rotate` is self-rotation and must never be retried automatically.
  The mirror does not use the idempotency framework; all other contract mutations are naturally
  idempotent absolute-set operations, which is what makes the client retry policy safe.

## User registration and team assignment before budget writes

User budget writes are team-scoped. Before calling `PUT /admin/budgets/user/{id}`,
`PUT /admin/budgets/user/{id}/app/{client}`, or
`PUT /admin/budgets/user/{id}/app-group/{group}`, provision the user in the gateway and verify
that the gateway user has a team. The client sequence is:

1. Put the user in the correct Cognito team group, or ensure the SAML/ADFS group claim carries
   the mapped team group.
2. Call `POST /admin/users/sync-cognito/user/{username}` (or the group/full sync endpoint when
   reconciling several users) to register or update the gateway user.
3. Use the returned/listed gateway `user_id`; confirm with
   `GET /admin/users?email=<gateway-email>` that `team_id` is non-null before the first budget write.

If the user exists but has no team, the app-group `PUT` fails with 403 `user_not_in_team`; no
group-budget row is written and no budget-cache invalidation is scheduled. Correct the group or
team mapping and re-run sync before retrying the budget write.

## Authentication and token lifecycle

Mirror calls use:

```text
Authorization: Bearer svc-<64 hex lowercase chars>
```

This is not a generic service token. It must be an AICM-scoped integration token issued by a human
admin through `POST /admin/service-tokens` with a `scopes` array (human admin JWT; the legacy
`/aicm/v1/service-tokens` bootstrap route was removed). Valid scopes: `users:read`, `users:write`,
`users:sync`, `budgets:read`, `budgets:write`, `models:read`, `tokens:read`, `tokens:rotate`.
`allowed_cidrs` and `rate_limit_per_min` may be set at issuance only together with scopes.

AICM-scoped `svc-` tokens are accepted only on `/aicm/v1/admin/*` contract routes. They are rejected
on every real `/admin/*` route. Generic `svc-` tokens and human JWTs are rejected on the mirror.
Rotation preserves the AICM scopes, CIDR restrictions, lineage, and `svc-` prefix. Token issuance
remains human-admin-only; service tokens cannot issue new service tokens. While the feature is off,
an existing AICM-scoped token remains unusable. If the feature is re-enabled, a token that has not
expired or been revoked may become usable again; when rollback must permanently invalidate it, a
human administrator must revoke the required lineage with `DELETE /admin/service-tokens/{token_id}`
and review remaining scoped tokens, scopes, and CIDRs before re-enable.

> **Legacy removal:** the phase-0a lifecycle routes (`/aicm/v1/users/provision`, `/deactivate`,
> legacy `/aicm/v1/service-tokens` operations) and the stripped-path legacy surface were removed
> (they had zero consumers — AICM manages Cognito directly via AWS SDK and calls only the mirror).
> Legacy `itg-` tokens no longer authenticate anywhere.

## Network path and VPN routing — manual management (not terraform)

The AICM server (a DSK Private Cloud VM, e.g. `10.166.227.29`) communicates with AWS **directly** — it does not traverse the DSK proxy. For this path to work, AWS needs a return route toward the server prefix. However, the target resources — the VPN connection (`SSIR-PaloAlto-VPN`, `vpn-0127d5317079256ec`) and VGW route propagation — are **manually operated infrastructure outside terraform management**. Routing must therefore be configured manually via AWS CLI/console, not terraform; `./deploy apply` neither creates nor modifies this routing.

```bash
# Add the server prefix route to the static VPN connection (manual, one-time)
aws ec2 create-vpn-connection-route \
  --vpn-connection-id vpn-0127d5317079256ec \
  --destination-cidr-block <aicm-server-ip>/32 --region ap-south-1
```

- Added routes propagate automatically into the VPC route tables via VGW propagation (takes a few minutes to become `active`).
- On 2026-12-02, `10.166.227.29/32` was added this way (requested by the DSK Security SW team). If the VPN connection is ever recreated, this route is lost and **must be re-added manually**.
- Palo Alto is a policy-based VPN: independently of AWS-side routing, the tunnel's encryption domain (proxy IDs / traffic selectors) on the DSK side must include the prefix, or traffic will not pass through the tunnel — this is DSK's responsibility.
- Independently of routing, the server IP must also be present in both the ALB security group ingress (`allowed_cidrs` in `gateway.yaml` — terraform/helm managed) and the service token's `allowed_cidrs` (set at issuance). All three must be correct for connectivity to work.

## Issue an AICM service token

Use an internal environment where AICM activation is complete. Set `ADMIN_API_URL` to the Admin API base URL for that environment and `ADMIN_JWT` to the JWT of a signed-in human administrator. Send the issuance request to `POST /admin/service-tokens`.

### Obtain ADMIN_JWT

**Browser extraction — the only path that works for every administrator, including SAML-federated ones.** Sign in to the Admin UI, then copy the value of the `admin_jwt` cookie from the developer tools (F12) → Application → Cookies into a shell variable.

```bash
export ADMIN_JWT='<copied cookie value>'
```

SAML-federated administrators have no Cognito password, so they cannot receive a token through the API and must use this path.

**Cognito CLI — only for native Cognito accounts (accounts with a directly set password).**

```bash
aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH \
  --client-id <app-client-id> \
  --auth-parameters USERNAME=<email>,PASSWORD=<password> \
  --query 'AuthenticationResult.IdToken' --output text
```

Cautions:

- The JWT expires after **12 hours** (the Cognito id_token_validity of this deployment). Obtain it just before issuance; if it expires, sign in again and copy a fresh one. The service token itself is a long-lived credential, so the JWT is needed only at the moment of issuance.
- The JWT is the administrator session itself — do not leave it in files or shell history. Signing out of the browser after the work invalidates it along with the session.

This example issues a token for model lookup with a 30-day lifetime. Include at least one scope and grant the scopes needed for the APIs AICM will call. Replace the example `192.0.2.10/32` with the AICM source CIDR observed by the Admin API. Omitting `allowed_cidrs` or specifying an empty list leaves the token without an IP restriction. `expiry_days` accepts 1–365 days and defaults to 90. To override the write request limit, set `rate_limit_per_min`.

```bash
response_file="$(mktemp)"
curl --fail --silent --show-error --request POST \
  --header "Authorization: Bearer ${ADMIN_JWT}" \
  --header 'Content-Type: application/json' \
  --output "$response_file" \
  --data-binary @- "${ADMIN_API_URL%/}/admin/service-tokens" <<'JSON'
{
  "name": "aicm-model-read",
  "expiry_days": 30,
  "scopes": ["models:read"],
  "allowed_cidrs": ["192.0.2.10/32"]
}
JSON
```

1. Confirm that `integration` is `aicm`, then review `scopes`, `allowed_cidrs`, and `expires_at`. Keep the `id` for identification and revocation.
2. Save the full `svc-` value from the one-time `token` field in the approved secret store, then delete the temporary response file.
3. From an allowed source, load the stored token as `AICM_SERVICE_TOKEN` and run the lookup below. HTTP `200` returns the model list.

```bash
curl --fail --silent --show-error \
  --header "Authorization: Bearer ${AICM_SERVICE_TOKEN}" \
  "${ADMIN_API_URL%/}/aicm/v1/admin/models"
```

For a `403` at issuance, check the human administrator's permissions and the AICM activation state. For a `403` on the lookup, check that the token has `models:read` and that the request comes from an allowed CIDR.

## Rate limits and retries

Per-token-lineage fixed-window rate limits are enforced in read/write/sync classes. HTTP 429 responses
carry `Retry-After`. Recommended client behavior is the contract behavior:

- 401: refresh/rotate credential state, then retry once.
- 408, 429, or 5xx: exponential backoff, at most three tries.
- Never retry `POST /admin/service-tokens/rotate` automatically.
- Propagate `x-request-id` on every call.

Cognito sync endpoints can be long-running. The service batches commits, uses a PostgreSQL advisory
lock for whole-pool sync mutual exclusion, and database command timeouts bound individual statements.

## Error format

Errors use the admin-api envelope:

```json
{"error":{"type":"forbidden","code":"insufficient_scope","message":"token lacks required scope"}}
```

Validation failures use the same envelope with field details where available. Mirror calls to a path
outside the contract allowlist are not mounted (404); a valid integration token used on the wrong
AICM surface receives 403 `integration_surface_forbidden`.

## Admin/system target protection

AICM cannot modify gateway ADMIN users, service accounts, or system users through user or user-budget
mutations, including USER-scope `PUT /admin/budgets/spent` seeds. A batch containing any protected
USER scope is refused atomically before budget tables or Redis are touched. Refusals return 403 and
are audited (`AICM_ADMIN_TARGET_REFUSED`). Reads are not target-guarded: the contract needs org-wide
lookup for reconciliation, so protection applies to mutations only. Cognito sync does not demote,
deactivate, or alter admin-group/admin-account users through the sync-path lifecycle protections.
