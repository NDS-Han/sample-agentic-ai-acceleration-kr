# Identity, authorization, and VK issuance burst guards

[한국어](identity.md) · **English** · [Comparison index](README.en.md)

Web provisioning, employee key issuance, long-lived agent keys, and administrative tokens have different lifetimes and permissions. The changes below identify operational symptoms and the code boundaries for issuance, revocation, and group mapping.

## VK issuance burst guard

- **Before** — Baseline OIDC exchange issued a new key per request and combined replacement and insertion into one DB operation. A DB round-trip optimization for boot load already existed.
- **Problem** — CLI helper retries within seconds caused the same user's keys to be issued and retired repeatedly. A freshly issued key could already be replaced on first use, and unconditional reuse could exceed the SSO or policy lifetime.
- **Solution** — Human keys can reuse an ACTIVE key issued within five seconds for the same user and issuance kind, if its expiry fits the new request. If the Redis mapping is missing, the service rechecks key state under lock and repairs it where possible. Explicit long-lived Agents rotation is excluded from deduplication. Separate repeated exchanges, actual new keys, and post-rotation authentication failures during an investigation.

Evidence `3f46295c` · `7367a4db` · [key service](../../../admin-api/src/app/services/key_service.py) · [VK tests](../../../admin-api/tests/unit/test_key_service.py)

## Exchange admission, concurrent sign-in, and readiness

- **Before** — Exchange verified JWTs, resolved DB users and teams, and issued keys. The baseline already had reduced prefetched work and some process-local readiness handling.
- **Problem** — Repeated exchanges from one source consumed expensive work in a short window. Dependency probes and sign-in traffic competing for the same resources could propagate DB or Redis latency into readiness failures and retries.
- **Solution** — Exchange and web provisioning share a per-IP fixed-window limit. The current code allows 10 per minute and bypasses the limiter decision if the counter is unavailable. For a shared egress, correlate 429s with traffic distribution. Admin API uses process probes, while the proxy separates startup and readiness state from dependency diagnostics.

Evidence `b44e5daa` · `b73d917a` · [OIDC router](../../../admin-api/src/app/routers/auth_oidc.py) · [exchange limit tests](../../../admin-api/tests/unit/test_exchange_rate_limit.py) · [admin readiness](../../../admin-api/src/app/routers/internal.py)

## Revocation consistency, service accounts, and agent VKs

- **Before** — The baseline tied short-lived employee keys to SSO sessions and supported replacement and revocation.
- **Problem** — Races between issuance, conversion, and revocation could leave an old credential in Redis. Automation depending on a person's session renewal could stop running.
- **Solution** — Persisted key hashes and durable revocation allow active status to be rechecked under lock. Service accounts block employee OIDC and STS issuance and receive long-lived Agents VKs in opted-in environments. Key prefixes identify per-key activity. Revocation notifications and optional expired-key cleanup complete the lifecycle.

Evidence `3f46295c` · `e2ba905f` · `a1d528fd` · `ad189d43` · `227bd3ea` · [agent account router](../../../admin-api/src/app/routers/service_accounts.py)

## Web provisioning and team and role synchronization

- **Before** — The baseline included Cognito OIDC exchange and administrative tools. IdP sign-in and enrollment in the gateway database could occur separately.
- **Problem** — An IdP login could succeed before a gateway user or team existed. Enumerating only pool groups could miss federated users, while synchronization could overwrite manual assignments or protected administrators.
- **Solution** — The web callback calls `POST /v1/auth/provision` before reading the profile and role. This path issues no VK. CLI login uses `/v1/auth/exchange`. Full and individual Cognito sync handle pool membership and configured group claims, with assignment-source, required-group, and protected-admin rules. Confirm team assignment and policy separately from successful login.

Evidence `033d0632` · `1ab19b29` · `de9609ee` · [group mapping (KO)](../guides/identity/ad-sync.md) · [group mapping (EN)](../guides/identity/ad-sync.en.md)

## ADFS SAML and Cognito group delivery

- **Before** — Baseline sign-in used Cognito OIDC and interpreted group permissions from Cognito claims.
- **Problem** — ADFS requires a separate RP Identifier, HTTPS ACS, and attribute mappings. Even a valid group assertion can fail enrollment or authorization when the app client cannot write the mapped attribute or the gateway reads a different claim.
- **Solution** — `infra.cognito_saml` owns the SAML IdP, metadata, mappings, and provider details. The RP is `urn:amazon:cognito:sp:<pool-id>` and the HTTPS ACS ends in `/saml2/idpresponse`. Environments mapping `custom:groups` need app-client write permission. The snapshot's Terraform includes `custom:groups` in the read attribute list, with write attributes limited to email and name. Verify assertion to gateway role, login after group removal, and the break-glass native administrator.

Evidence `85f608a9` · `6d382cd4` · [Cognito Terraform](../../../deployment/terraform/modules/cognito/main.tf) · [ADFS runbook (KO)](../guides/identity/adfs-sso.md) · [ADFS runbook (EN)](../guides/identity/adfs-sso.en.md)

## AICM stage activation and break-glass access

- **Before** — The rollout supported Cognito-only sign-in followed by ADFS SAML. The first mirror had a separate activation flag.
- **Problem** — A flag by itself could expose integration routes before the SAML provider, JWT group authority, and Cognito pool configuration were ready.
- **Solution** — Operate in three stages: native Cognito, ADFS through Cognito, and AICM after ADFS readiness. AICM requires explicit opt-in, a named SAML provider, a validated HTTPS Cognito issuer, matching pool and region, configured audience, and `cognito:groups`. `dev` and `development` are blocked. This gate evaluates local configuration. Deployment verification covers actual ADFS sign-in, internal ingress, and break-glass access.

Evidence `cf4b8c1e` · `6e8d2417` · `d447664e` · [AICM activation](../../../admin-api/src/app/core/aicm_activation.py) · [Admin API comparison (KO)](admin-api.md) · [Admin API comparison (EN)](admin-api.en.md)
